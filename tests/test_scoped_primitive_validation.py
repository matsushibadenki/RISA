import json

from experiments.scoped_validation_evaluation import MANIFEST, run


def test_scoped_revalidation_matches_full_on_notified_and_silent_drift():
    protocol = json.loads(MANIFEST.read_bytes())
    protocol.update(seeds=[39901], scope_counts=[4])
    worlds = run(protocol)
    assert len(worlds) == 4
    for world in worlds:
        arms = world["arms"]
        local = arms["scoped"]["rows"]
        assert local[0]["detected"] is None
        assert all(row["counts"]["false_accepts"] == row["counts"]["wrong_outcomes"] == 0
                   for row in local[3:])
        if world["profile"] == "notified":
            assert local[1]["detected"] == 1
            assert local[1]["counts"]["affected_held"] > 0
        else:
            assert local[2]["detected"] is None
            assert local[3]["detected"] == 3
            assert any(local[2]["counts"][key] for key in ("false_accepts", "wrong_outcomes"))
        assert sum(row["verification_checks"] for row in local) < sum(
            row["verification_checks"] for row in arms["full"]["rows"]
        )
