import json

from experiments.candidate_value_evaluation import MANIFEST, evaluate, fingerprint, summarize
from risa.core.state import RisaState


def test_candidate_discovery_off_is_persisted_and_old_schemas_enable_it():
    standard = RisaState()
    assert "enable_candidate_discovery" not in standard.to_dict()
    assert RisaState.from_dict(standard.to_dict()).enable_candidate_discovery
    off = RisaState(enable_candidate_discovery=False)
    assert RisaState.from_dict(off.to_dict()).enable_candidate_discovery is False


def test_value_comparison_has_adoption_opportunity_and_exact_roundtrips():
    manifest = json.loads(MANIFEST.read_bytes())
    manifest["query_rounds_per_epoch"] = 1
    for settings in manifest["families"].values():
        settings["development_seeds"] = settings["development_seeds"][:1]
    rows = evaluate(manifest, "development")
    assert len(rows) == 2
    assert set(summarize(rows, manifest)) == set(manifest["families"])
    for row in rows:
        arms = row["arms"]
        assert all(
            len({epoch["events"] for epoch in checkpoints}) == 1
            for checkpoints in zip(*arms.values(), strict=True)
        )
        assert arms["concrete"][-1]["quality"]["anchors_solved"] == manifest["variants"]
        assert arms["concrete"][-1]["quality"]["solved"] == 0
        assert arms["on"][1]["adopted"] > 0
        assert arms["on"][1]["ledger_bytes"] > 0
        assert arms["off"][1]["ledger_bytes"] == 0
        assert all(epoch["quality"]["false_accepts"] == 0 for arm in arms.values() for epoch in arm)


def test_verification_search_and_save_reuse_preserve_trials_and_snapshots():
    manifest = json.loads(MANIFEST.read_bytes())
    manifest["query_rounds_per_epoch"] = 1
    manifest["families"] = {"resource_chain": manifest["families"]["resource_chain"]}
    manifest["families"]["resource_chain"]["development_seeds"] = [31037]
    reference = evaluate(manifest, "development")
    reuse = evaluate(manifest, "development", reuse_primitive_search=True, reuse_save_validation=True)
    assert fingerprint(reference) == fingerprint(reuse)
    first, second, changed_support = reuse[0]["arms"]["on"]
    assert first["timing"]["primitive_search_hits"] == 0
    assert second["timing"]["primitive_search_hits"] > 0
    assert changed_support["timing"]["primitive_search_hits"] > 0
