from dataclasses import replace

import pytest

from experiments.translation_coverage_evaluation import _confirmed_response, apply_budget, frozen_inputs, interpret, run_arm
from experiments.translation_coverage_workloads import confirmation, probe, worlds
from risa.evaluation.scoped_alarm_adapter import ScopedAlarmAdapter
from risa.evaluation.translation_coverage import TranslationCoverage


@pytest.mark.parametrize("language", ["ja", "zh-Hans"])
def test_clause_omission_and_same_name_swap_are_not_equivalent(language):
    protocol, corpus = frozen_inputs()
    world = next(worlds(protocol))
    adapter = ScopedAlarmAdapter(allow_disjoint_exclusion=True)
    coverage = TranslationCoverage(adapter)
    for case in ("preserved_exclusion", "dropped_same_scope_denial", "dropped_other_scope_denial", "wrong_target_confirmable"):
        item = probe(protocol, corpus, world, case, language)
        current = adapter.convert("en", item.english, item.translated)
        verified = coverage.compare(language, item.source, item.original, item.english, item.translated)
        assert current.request is not None
        if case == "preserved_exclusion":
            assert verified.input == item.gold and verified.reason == "matched"
        else:
            assert verified.input.request is None
        if case == "dropped_same_scope_denial":
            assert verified.reason == "source_withheld" and not verified.may_confirm
        if case == "dropped_other_scope_denial":
            assert verified.reason == "clause_count" and verified.may_confirm
        if case == "wrong_target_confirmable":
            assert current.request.target != item.gold.request.target
            assert verified.reason == "reference_mismatch" and verified.source_request == item.gold.request


def test_confirmation_matches_source_target_revision_origin_and_budget():
    protocol, corpus = frozen_inputs()
    world = next(worlds(protocol))
    items = [probe(protocol, corpus, world, case, "ja") for case in (
        "wrong_target_confirmable", "wrong_target_stale", "wrong_target_unavailable", "wrong_target_after_cap",
    )]
    decisions = interpret("source_coverage", ScopedAlarmAdapter(allow_disjoint_exclusion=True), items)
    result, receipts, trace = apply_budget(world, items, decisions, 3)
    assert len(receipts) == 3 and result[0] == items[0].gold
    assert all(item.request is None for item in result[1:])
    assert [state for _, state in trace] == ["confirmed", "stale", "unavailable", "budget_exhausted"]
    assert apply_budget(world, items, decisions, 3, receipts) == (result, receipts, trace)
    first = items[0]
    receipt = confirmation(world, first)
    assert _confirmed_response(first, decisions[0], replace(receipt, origin="another_world"), receipt.origin)[1] == "wrong_origin"
    other, = (ref.id for ref in first.original.references if ref.scope == "personal" and ref.id != first.gold.request.target)
    assert _confirmed_response(first, decisions[0], replace(receipt, target=other), receipt.origin)[1] == "disagrees"


def test_equivalent_english_trailing_scope_needs_no_confirmation():
    protocol, corpus = frozen_inputs()
    world = next(worlds(protocol))
    item = probe(protocol, corpus, world, "clean", "ja")
    clause = item.english.removeprefix("Personal profile only: ")
    pivot = f"{clause} only in the personal profile"
    guard = TranslationCoverage(ScopedAlarmAdapter(allow_disjoint_exclusion=True))
    result = guard.compare(item.language, item.source, item.original, pivot, item.translated)
    assert result.input == item.gold and result.reason == "matched" and not result.may_confirm


def test_confirmation_receipts_restore_but_proof_stays_withdrawn_on_conflict(tmp_path):
    protocol, corpus = frozen_inputs()
    world = next(worlds(protocol))
    item = probe(protocol, corpus, world, "wrong_target_confirmable", "ja")
    checkpoints, _ = run_arm(protocol, world, [item], "source_coverage", tmp_path)
    assert [row["complete"][1][0]["status"] for row in checkpoints] == ["plan", "no_plan", "plan"]
    assert all(row["confirmations"][item.id]["revision"] == item.revision for row in checkpoints)
