from types import SimpleNamespace

import pytest

from experiments.independent_alarm_translation import _generate
from experiments.multilingual_scope_evaluation import english_probes, frozen_inputs, review, run_arm
from experiments.multilingual_scope_workloads import probe, worlds
from risa.evaluation.annotated_alarm_adapter import AlarmContext, AlarmReference
from risa.evaluation.scoped_alarm_adapter import ScopedAlarmAdapter


@pytest.mark.parametrize("language", ["ja", "zh-Hans"])
def test_disjoint_exclusion_recovers_only_an_explicit_unambiguous_request(language):
    protocol, corpus = frozen_inputs()
    world = next(worlds(protocol))
    additions, _, _ = review(protocol, corpus, "common_event")
    base = ScopedAlarmAdapter(additions)
    scoped = ScopedAlarmAdapter(additions, allow_disjoint_exclusion=True)
    pairs = {case: probe(corpus, world, case, language) for case in protocol["cases"]}
    independent = pairs["exclude_other_scope"]
    assert base.convert(language, independent.text, independent.context).request is None
    assert scoped.convert(language, independent.text, independent.context) == independent.gold
    for case in ("exclude_selected_scope", "deny_body_with_exclusion", "out_of_scope_with_exclusion",
                 "shared_name_unqualified", "duplicate_in_scope", "exclusion_without_positive_scope", "compound_affirmative"):
        item = pairs[case]
        assert scoped.convert(language, item.text, item.context) == item.gold


def test_equal_review_slots_and_english_pivot_consumes_generated_input():
    protocol, corpus = frozen_inputs()
    for arm in ("common_event", "translate_first", "human_annotation"):
        _, _, count = review(protocol, corpus, arm)
        assert count == protocol["review_slots_per_arm"]
    world = next(worlds(protocol))
    natural = probe(corpus, world, "natural", "ja")
    english, = english_probes(corpus, world, [natural], [{"english": "Independently generated sample."}])
    assert english.text == "Independently generated sample."
    assert english.text != corpus[world.id]["locales"]["en"]["utt"]
    assert english.context.references[0].id == natural.context.references[0].id


@pytest.mark.parametrize("body", ["Should I set an alarm named R17?", "Set an alarm named R17 in the work settings."])
def test_a_question_or_second_scope_in_the_main_clause_still_blocks_execution(body):
    context = AlarmContext("owner", ("personal", "work"), "personal",
                           (AlarmReference("alarm", "personal", "R17"),), 3.)
    source = f"In the personal settings: {body} Do not change the work settings."
    assert ScopedAlarmAdapter(allow_disjoint_exclusion=True).convert("en", source, context).request is None


def test_english_trailing_scope_preserves_the_named_target():
    protocol, corpus = frozen_inputs()
    additions, _, _ = review(protocol, corpus, "translate_first")
    context = AlarmContext("owner", ("personal", "work"), "personal",
                           (AlarmReference("own", "personal", "R17"), AlarmReference("other", "work", "R17")), 3.)
    text = "Set the R17 alarm only for personal settings. Do not change the work settings."
    assert ScopedAlarmAdapter(additions).convert("en", text, context).request is None
    request = ScopedAlarmAdapter(additions, allow_disjoint_exclusion=True).convert("en", text, context).request
    assert request.action == "alarm_set" and request.target == "own"


def test_unknown_translated_scope_cannot_hide_a_second_instruction():
    context = AlarmContext("owner", ("personal", "work"), "personal",
                           (AlarmReference("own", "personal", "R17"), AlarmReference("other", "work", "R17")), 3.)
    text = "In the personal profile, set an alarm named R17. Then set an alarm named R17 in the family portal."
    registered = ScopedAlarmAdapter(allow_disjoint_exclusion=True, reject_extra_clause=False)
    hardened = ScopedAlarmAdapter(allow_disjoint_exclusion=True)
    assert registered.convert("en", text, context).request.target == "own"
    assert hardened.convert("en", text, context).status == "ambiguous_scope"


def test_translated_space_markers_are_decoded_to_whitespace():
    engine = SimpleNamespace(translate_batch=lambda *args, **kwargs: [SimpleNamespace(hypotheses=[["token"]])])
    tokenizer = SimpleNamespace(encode=lambda *args, **kwargs: [["source"]],
                                decode=lambda *args: ["▁Set▁an▁alarm for R17"])
    assert _generate(engine, tokenizer, ["源文"], {"beam_size": 4, "max_batch_size": 16}, "") == ["Set an alarm for R17"]


def test_cold_scope_recovery_and_stale_evidence_do_not_reopen_proof(tmp_path):
    protocol, corpus = frozen_inputs()
    world = next(worlds(protocol))
    selected = [probe(corpus, world, case, "ja") for case in ("exclude_other_scope", "exclude_selected_scope")]
    additions, _, _ = review(protocol, corpus, "common_event")
    checkpoints, _, _, _ = run_arm(protocol, corpus, world, selected, additions, [], "common_event", tmp_path)
    assert [[row["status"] for row in checkpoint["warm"][1]] for checkpoint in checkpoints] == [
        ["unmapped", "unmapped"], ["plan", "unmapped"], ["no_plan", "unmapped"], ["plan", "unmapped"],
    ]
