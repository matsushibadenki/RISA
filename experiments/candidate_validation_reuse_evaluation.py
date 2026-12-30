"""Measure two exact reuse paths on new candidate-value worlds."""

from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path

from experiments.candidate_value_evaluation import FROZEN_SHA256, MANIFEST, compact, evaluate, fingerprint, summarize


INPUTS = Path(__file__).with_name("g3_validation_search_reuse_manifest.json")
FROZEN = "8ba92828110dfff9544f15adcb8da96cc852d0a8bc77f018405d88efbbd5bf25"
MODES = {"reference": (False, False), "search": (True, False), "save": (False, True), "both": (True, True)}


def protocol_for_study():
    raw, base = INPUTS.read_bytes(), MANIFEST.read_bytes()
    if sha256(raw).hexdigest() != FROZEN or sha256(base).hexdigest() != FROZEN_SHA256:
        raise ValueError("the frozen candidate validation inputs changed")
    inputs, protocol = json.loads(raw), json.loads(base)
    for family, settings in protocol["families"].items():
        seeds = inputs[family]
        assert not set(seeds) & set(settings["final_seeds"] + settings["development_seeds"])
        settings["final_seeds"] = seeds
    return inputs, protocol


def phases(rows):
    output = {}
    for row in rows:
        totals = output.setdefault(row["family"], {key: 0 for key in ("validation", "save", "total", "hits", "calls")})
        for epoch in row["arms"]["on"]:
            timing = epoch["timing"]
            for name in ("validation", "save"):
                totals[name] += timing["costs"].get(name, {}).get("cpu", 0)
            totals["hits"] += timing["primitive_search_hits"]
            totals["calls"] += epoch["validation_calls"]
        totals["total"] += row["arms"]["on"][-1]["timing"]["cumulative"]["cpu"]
    return output


def run(inputs, protocol, order):
    reference, modes = None, {}
    for name in order:
        search, save = MODES[name]
        rows = evaluate(protocol, "final", reuse_primitive_search=search, reuse_save_validation=save)
        semantic = sha256(compact(fingerprint(rows))).hexdigest()
        if reference is None:
            reference = semantic
        assert semantic == reference
        modes[name] = dict(cost=phases(rows), candidate_value=summarize(rows, protocol))
        print(f"Exact candidate validation and persistence: {name}", flush=True)
    comparison = {}
    for family, ref in modes["reference"]["cost"].items():
        comparison[family] = {
            mode: {axis: 1 - result["cost"][family][axis] / ref[axis] for axis in ("validation", "save", "total")}
            for mode, result in modes.items() if mode != "reference"
        }
    passed = all(row["search"]["validation"] >= inputs["min_validation_cpu_saving"] for row in comparison.values())
    return dict(frozen=FROZEN, semantic_sha256=reference, modes=modes, savings=comparison, search_gate=passed)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    inputs, protocol = protocol_for_study()
    if args.compare:
        a, b = (json.loads(path.read_bytes()) for path in (args.output, args.compare))
        if a["frozen"] != FROZEN or b["frozen"] != FROZEN or a["semantic_sha256"] != b["semantic_sha256"]:
            raise ValueError("validation, complete results, proofs or persisted content differ")
        print(a["semantic_sha256"])
    else:
        order = tuple(MODES)
        report = run(inputs, protocol, order[::-1] if args.reverse else order)
        args.output.write_bytes(compact(report) + b"\n")
        print(json.dumps(report["savings"], sort_keys=True))
