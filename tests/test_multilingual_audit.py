import pytest

from experiments.multilingual_audit_evaluation import frozen_inputs, run
from experiments.multilingual_audit_workloads import language_probe, worlds
from risa.evaluation.annotated_alarm_adapter import AlarmContext, AlarmReference, AnnotatedAlarmAdapter, reviewed_additions


def test_reviewed_development_phrase_improves_unseen_utterance_without_using_its_annotation():
    protocol, corpus = frozen_inputs()
    world = next(world for world in worlds(protocol) if world.id == "1913")
    probe = language_probe(protocol, corpus, world, "plain", "ja")
    assert AnnotatedAlarmAdapter().convert("ja", probe.text, probe.context).status == "unknown_action"
    additions = reviewed_additions(protocol["dictionary_revisions"], corpus, ["ja"])
    assert AnnotatedAlarmAdapter(additions).convert("ja", probe.text, probe.context) == probe.gold
    with pytest.raises(ValueError, match="unverified"):
        reviewed_additions([["ja", "alarm_set", "起こして", 1913]], corpus, ["ja"])


@pytest.mark.parametrize(("text", "status"), [
    ("Can you not set an alarm for nine am", "negation"),
    ("Set an alarm for nine am in the work account", "ambiguous_scope"),
    ("Use any profile except the personal profile: set an alarm for nine am", "unsupported_scope"),
    ("Work profile only: set an alarm for nine am", "out_of_scope"),
])
def test_policy_never_interprets_negation_or_out_of_scope_as_an_approved_request(text, status):
    context = AlarmContext("owner", ("personal", "work"), "personal", (AlarmReference("alarm", "personal", "nine am"),), 3.)
    decoded = AnnotatedAlarmAdapter().convert("en", text, context)
    assert decoded.status == status and decoded.request is None


def test_full_results_and_versions_match_on_restore_with_or_without_conversion():
    protocol, corpus = frozen_inputs()
    protocol["test_ids"] = {"alarm_set": [533, 1913], "alarm_remove": [59, 560]}
    result = run(protocol, corpus)
    summary = result["summary"]["arms"]
    assert result["summary"]["dictionary_gate"]
    assert summary["common_event"]["counts"]["base"]["conversion_holds"] > summary["common_event"]["counts"]["updated"]["conversion_holds"]
    assert summary["human_annotation"]["counts"]["updated"]["transfer_failures"] == 8
    assert summary["human_annotation"]["counts"]["conflict"]["transfer_failures"] == 24
    assert summary["human_annotation"]["counts"]["reconfirmed"]["correct"] == 16
    assert all(stage["false_accepts"] == 0 for row in summary.values() for stage in row["counts"].values())
