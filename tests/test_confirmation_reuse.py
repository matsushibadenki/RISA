from experiments.confirmation_reuse_evaluation import frozen_inputs, run_arm
from experiments.confirmation_reuse_workloads import worlds
from risa.evaluation.confirmation_reuse import ConfirmationBinding, ScopedConfirmationCache


def test_receipt_survives_unrelated_evidence_change_but_not_source_or_own_proof_change():
    cache = ScopedConfirmationCache()
    primary = ConfirmationBinding("source-and-target-v1", "primary-proof-v1")
    secondary = ConfirmationBinding("other-input-v1", "secondary-proof-v1")
    receipt = {"origin": "catalog", "query_id": "primary", "revision": 1, "action": "alarm_set", "target": "a"}
    cache.remember("primary", primary, receipt)
    cache.remember("secondary", secondary, {**receipt, "query_id": "secondary"})
    restored = ScopedConfirmationCache.from_dict(cache.to_dict())
    changed_secondary = ConfirmationBinding("other-input-v1", "secondary-proof-v3")
    assert restored.discard_changed({"primary": primary, "secondary": changed_secondary}) == 1
    assert restored.get("primary", primary) == receipt
    restored.get("primary", primary)["target"] = "wrong"
    assert restored.get("primary", primary) == receipt
    assert restored.get("secondary", changed_secondary) is None
    assert restored.get("primary", ConfirmationBinding("source-and-target-v1", "primary-proof-v3")) is None
    assert restored.discard_changed({"primary": ConfirmationBinding("source-and-target-v2", "primary-proof-v1")}) == 1
    assert restored.to_dict() == {}


def test_priority_and_reuse_agree_after_cold_restore_and_respect_rule_scope(tmp_path):
    protocol, corpus = frozen_inputs()
    world = next(worlds(protocol))
    policies = {name: run_arm(protocol, corpus, world, name, tmp_path / name)["checkpoints"]
                for name in ("fixed_order", "priority", "reuse")}
    early = {row["stage"]: row for row in policies["reuse"]}
    assert early["secondary_conflict"]["reuse_by_case"]["primary"] or early["secondary_conflict"]["reuse_by_case"]["natural"]
    assert not early["primary_conflict"]["reuse_by_case"]["primary"]
    assert not early["primary_reconfirmed"]["reuse_by_case"]["primary"]
    assert sum(row["counts"]["correct"] for row in policies["priority"]) > sum(
        row["counts"]["correct"] for row in policies["fixed_order"])
    for original, reused in zip(policies["priority"], policies["reuse"], strict=True):
        assert set(original["correct"]) <= set(reused["correct"])
        assert all(original["snapshot"][name] == reused["snapshot"][name] for name in ("state.json", "evidence.json"))
        assert reused["attempts"]["acquired"] <= protocol["confirmation_budget_per_world_checkpoint"]


def test_changed_query_revision_prevents_reuse_even_with_unrelated_correction(tmp_path):
    protocol, corpus = frozen_inputs()
    world = next(world for world in worlds(protocol) if world.traffic == "rotating")
    rows = run_arm(protocol, corpus, world, "reuse", tmp_path)["checkpoints"]
    changed = [row for row in rows if row["stage"] in protocol["rotate_query_revisions_at"]]
    assert all(row["attempts"].get("reused", 0) == 0 for row in changed)
    assert any(row["attempts"]["expired"] > 0 for row in changed)
