import json
import random

from experiments.plan_payback_evaluation import MANIFEST, evaluate
from experiments.temporal_candidate_evaluation import _paired_bootstrap_interval


def test_paired_bootstrap_preserves_seeded_interval():
    resamples = {}
    for after, before in [
        ([0] * 20, [0] * 20),
        ([1] * 20, [0] * 20),
        ([0, 1] * 26, [1, 1, 0, 0] * 13),
    ]:
        for seed in (0, 42, 71453):
            rng = random.Random(seed)
            means = []
            for _ in range(1000):
                indexes = [rng.randrange(len(after)) for _ in after]
                means.append(sum(after[i] - before[i] for i in indexes) / len(after))
            means.sort()
            expected = round(means[24], 6), round(means[974], 6)
            assert _paired_bootstrap_interval(after, before, 1000, seed) == expected
            assert _paired_bootstrap_interval(after, before, 1000, seed, resamples=resamples) == expected
            reversed_means = sorted(-value for value in means)
            reversed_expected = round(reversed_means[24], 6), round(reversed_means[974], 6)
            assert _paired_bootstrap_interval(before, after, 1000, seed, resamples=resamples) == reversed_expected


def test_payback_counts_queries_and_cold_starts():
    protocol = json.loads(MANIFEST.read_text())
    protocol.update(seeds=protocol["seeds"][:1], query_round_checkpoints=[1, 2], checkpoint_intervals=[None, 2])
    rows = evaluate(protocol, verified_save=True)
    assert len(rows) == 8
    for row in rows:
        for result in row["quality"].values():
            assert result["false_accepts"] == result["invalid_plans"] == result["over_budget"] == 0
        if row["mode"] in {"replay", "table"}:
            startup, periodic = [row["schedules"][label] for label in ("startup", "2")]
            assert [sample["queries"] for sample in startup] == [14, 28]
            assert [sample["saves"] for sample in startup] == [1, 1]
            assert [sample["saves"] for sample in periodic] == [1, 2]
            assert periodic[-1]["snapshot"] == row["quality"]["earlier"]["snapshot_sha256"]
            cached = row["schedules"]["2_verified"]
            assert [sample["snapshot"] for sample in cached] == [sample["snapshot"] for sample in periodic]
            assert cached[-1]["phase_cpu"]["new_restore"] <= cached[-1]["save_cpu"]
            assert "backup_restore" not in cached[-1]["phase_cpu"]
