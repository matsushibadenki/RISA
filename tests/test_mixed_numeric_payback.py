import json

from experiments.mixed_numeric_payback_evaluation import MANIFEST, evaluate


def test_mixed_payback_tracks_changed_bytes_and_candidate_revalidation():
    protocol = json.loads(MANIFEST.read_text())
    protocol.update(seeds=protocol["seeds"][:1], round_checkpoints_per_epoch=[1, 2],
                    periodic_save_every_rounds=2)
    rows = evaluate(protocol)
    assert len(rows) == 6
    for row in rows:
        epochs = row["epochs"]
        assert len({epoch["snapshot"] for epoch in epochs}) == 3
        assert [epoch["timings"][0]["queries"] for epoch in epochs] == [46, 82, 46]
        assert [epoch["persistence_work"]["periodic"]["load_restore"] for epoch in epochs] == [2, 4, 6]
        # Each changed primary is checked once. Repeated saves reuse verification.
        assert epochs[-1]["persistence_work"]["periodic"]["new_restore"] == 3
        assert epochs[-1]["persistence_work"]["periodic"]["new_hit"] == 3
        assert [epoch["expected"]["solved"] for epoch in epochs] == (
            [3, 3, 3] if row["mode"] == "state" else [6, 6, 6]
        )
        if row["mode"] == "numeric":
            assert [epoch["retained"] for epoch in epochs] == [0, 6, 4]
            assert [len(epoch["validation"]) for epoch in epochs] == [12, 0, 4]
