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
        for epoch in epochs:
            storage = epoch["snapshot_breakdown"]
            assert sum(storage.values()) == epoch["saved_bytes"]
            assert storage["events"] and storage["graph"] and storage["rules"] and storage["evidence_references"]
            assert epoch["backup_bytes"]["periodic"] == epoch["saved_bytes"]
        assert [epoch["backup_bytes"]["updates"] for epoch in epochs] == [0, *(
            epoch["saved_bytes"] for epoch in epochs[:-1]
        )]
        assert [epoch["timings"][0]["queries"] for epoch in epochs] == [46, 82, 46]
        assert [epoch["persistence_work"]["periodic"]["load_restore"] for epoch in epochs] == [2, 4, 6]
        # Each changed primary is checked once. Repeated saves reuse verification.
        assert epochs[-1]["persistence_work"]["periodic"]["new_restore"] == 3
        assert epochs[-1]["persistence_work"]["periodic"]["new_hit"] == 3
        assert [epoch["expected"]["solved"] for epoch in epochs] == (
            [3, 3, 3] if row["mode"] == "state" else [6, 6, 6]
        )
        if row["mode"] == "numeric":
            table = next(control for control in rows if control["world"] == row["world"] and control["mode"] == "table")
            assert all(a["snapshot_breakdown"]["candidates"] > b["snapshot_breakdown"]["candidates"]
                       for a, b in zip(epochs, table["epochs"], strict=True))
            assert [epoch["retained"] for epoch in epochs] == [0, 6, 4]
            assert [len(epoch["validation"]) for epoch in epochs] == [12, 0, 4]
