"""Compare rebuilds and append updates for the factorized same-planner control."""
import argparse
import json
from pathlib import Path

from experiments.mixed_numeric_payback_evaluation import comparable_payload, evaluate as evaluate_mixed, fixed_input

MANIFEST = Path(__file__).with_name("g3_incremental_table_payback_manifest.json")


def evaluate(protocol):
    mixed = fixed_input(MANIFEST.with_name(protocol["mixed_manifest"]), protocol["mixed_sha256"])
    mixed["seeds"] = protocol["seeds"]
    return evaluate_mixed(mixed, compare_table=True, modes=("numeric", "table"))


def summarize(rows):
    if not rows:
        raise ValueError("No worlds were measured")
    worlds = {row["world"] for row in rows}
    numeric = [row for row in rows if row["mode"] == "numeric"]
    table = [row for row in rows if row["mode"] == "table"]
    for mode, group in (("numeric", numeric), ("table", table)):
        epochs = [epoch for row in group for epoch in row["epochs"]]
        print(mode, "positive solutions", sum(epoch["expected"]["solved"] for epoch in epochs),
              "false accepts", sum(epoch["expected"]["false_accepts"] for epoch in epochs))
    if any(epoch["expected"]["solved"] != 6 for row in rows for epoch in row["epochs"]):
        print("Incomplete coverage. Omit the equal-quality cost comparison.")
        return
    for variant in ("full", "view", "delta"):
        total = sum(epoch["table_build_cpu"][variant] for row in table for epoch in row["epochs"])
        print(variant, "table construction CPU ms", round(total * 1000, 2))
    for schedule in ("updates", "periodic"):
        for index in range(len(rows[0]["epochs"][0]["timings"])):
            count = sum(epoch["timings"][index]["queries"] for row in table for epoch in row["epochs"])
            costs = {}
            for name, group in (("numeric", numeric), ("table", table)):
                setup = sum(row["epochs"][-1]["setup_cpu"] for row in group)
                epochs = [epoch for row in group for epoch in row["epochs"]]
                operating = sum(epoch["timings"][index]["query_cpu"]
                                + sum(epoch["timings"][index]["persistence_cpu"][schedule].values())
                                for epoch in epochs)
                costs[name] = setup + operating
                if name == "table":
                    full_build = sum(epoch["table_build_cpu"]["full"] for epoch in epochs)
                    delta_build = sum(epoch["table_build_cpu"]["delta"] for epoch in epochs)
                    costs["delta"] = setup - full_build + delta_build + operating
            print(schedule, "queries per world", count // len(worlds),
                  {name: round(value * 1000, 2) for name, value in costs.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if args.compare:
        first, second = [json.loads(path.read_text()) for path in (args.report, args.compare)]
        if comparable_payload(first) != comparable_payload(second):
            raise ValueError("Results, evidence, work or snapshots differ")
        for report in (first, second):
            summarize(report)
    else:
        rows = evaluate(json.loads(MANIFEST.read_text()))
        args.report.write_text(json.dumps(rows, sort_keys=True) + "\n")
        summarize(rows)
