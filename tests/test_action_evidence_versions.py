from dataclasses import asdict, dataclass, replace
from types import SimpleNamespace

import pytest

from experiments.action_evidence_versions_evaluation import natural_attribution
from experiments.confirmation_reuse_evaluation import evidence_signatures
from risa.evaluation.action_evidence_versions import (
    ActionEvidenceVersions, EvidenceEdits, full_action_evidence_versions, on_demand_action_evidence_versions,
)
from risa.evaluation.annotated_alarm_adapter import Interpretation
from risa.evaluation.translation_coverage import Decision


@dataclass
class Rule:
    input_conditions: list[str]
    evidence_event_ids: list[str]
    validation_observation_revisions: dict[str, int]
    result: str = "done"

    def to_dict(self):
        return asdict(self)


def fixture():
    rules = {"one": Rule(["process:alarm_set"], ["shared"], {"panel": 1}),
             "two": Rule(["process:alarm_remove"], ["shared"], {"other": 1}),
             "three": Rule(["process:aux"], ["private"], {"other": 1})}
    events = {"shared": 1, "private": 1}
    observations = {"other": 1, "panel": 1}

    def proof(key):
        row = rules[key]
        return dict(events={ref: events[ref] for ref in row.evidence_event_ids},
                    observations={ref: observations[ref] for ref in row.validation_observation_revisions})

    return rules, events, observations, proof


def test_shared_support_and_observation_edits_rebuild_only_their_action_dependents():
    rules, events, observations, proof = fixture()
    index = ActionEvidenceVersions()
    first, work = index.refresh(rules, proof)
    assert first == full_action_evidence_versions(rules, proof)[0] and work["rebuilt_actions"] == 3
    assert index.refresh(rules, proof, EvidenceEdits())[1]["support_reads"] == 0

    events["shared"] = 2  # Same supporting ID and count, revised contents.
    actual, work = index.refresh(rules, proof, EvidenceEdits(event_ids=("shared",)))
    assert work["support_reads"] == 2
    assert actual == full_action_evidence_versions(rules, proof)[0]
    assert actual["aux"] == first["aux"] and actual["alarm_set"] != first["alarm_set"]

    observations["other"] = 2
    actual, work = index.refresh(rules, proof, EvidenceEdits(observation_ids=("other",)))
    assert work["validation_reads"] == 2 and actual == full_action_evidence_versions(rules, proof)[0]


def test_membership_and_same_id_rule_replacement_remove_old_dependencies():
    rules, _, _, proof = fixture()
    index = ActionEvidenceVersions()
    index.refresh(rules, proof)
    del rules["two"]
    rules["one"] = replace(rules["one"], evidence_event_ids=["private"], result="new")
    edited, work = index.refresh(rules, proof, EvidenceEdits(primitive_ids=("one",)))
    assert work["rebuilt_actions"] == 1 and "alarm_remove" not in edited
    assert edited == full_action_evidence_versions(rules, proof)[0]
    assert index.refresh(rules, proof, EvidenceEdits(event_ids=("shared",)))[1]["rebuilt_actions"] == 0


def test_refresh_without_feed_checks_every_action_and_a_failed_refresh_can_retry():
    rules, events, _, proof = fixture()
    index = ActionEvidenceVersions()
    index.refresh(rules, proof)
    del events["shared"]
    with pytest.raises(KeyError):
        index.refresh(rules, proof, EvidenceEdits(event_ids=("shared",)))
    events["shared"] = 3
    actual, work = index.refresh(rules, proof)
    assert actual == full_action_evidence_versions(rules, proof)[0] and work["rebuilt_actions"] == 3


def test_full_versions_preserve_the_existing_binding_bytes():
    rules, _, _, proof = fixture()
    legacy = evidence_signatures(SimpleNamespace(proof=proof), SimpleNamespace(structural_primitives=rules))
    assert full_action_evidence_versions(rules, proof)[0] == legacy
    assert ActionEvidenceVersions().refresh(rules, proof)[0] == legacy


def test_cold_versions_read_requested_actions_once_and_use_current_shared_proofs():
    rules, events, _, proof = fixture()
    original = full_action_evidence_versions(rules, proof)[0]
    events["shared"] = 2
    revised = full_action_evidence_versions(rules, proof)[0]
    del events["private"]
    version_for, work = on_demand_action_evidence_versions(rules, proof)
    assert version_for("unknown") is None and work["support_reads"] == 0
    assert version_for("alarm_set") == revised["alarm_set"] != original["alarm_set"]
    assert version_for("alarm_set") == revised["alarm_set"] and work["support_reads"] == 1
    assert version_for("alarm_remove") == revised["alarm_remove"] != original["alarm_remove"]
    assert work["support_reads"] == work["validation_reads"] == 2
    with pytest.raises(KeyError):
        version_for("aux")
    events["private"] = 1
    assert version_for("aux") == original["aux"]


def test_natural_holds_separate_source_grammar_budget_and_missing_rule():
    blocked = Interpretation("confirmation_required")
    items = [SimpleNamespace(id=key, case="natural_confirm", expected={}) for key in ("grammar", "budget", "rule")]
    decisions = [Decision(blocked, "source_withheld"), Decision(blocked, "reference_mismatch"), Decision(blocked, "matched")]
    ledger = {"trace": {"grammar": "not_requested", "budget": "budget_exhausted", "rule": "not_answerable"}}
    hold = {"status": "unmapped"}
    oracle = [{"status": "plan"}, {"status": "plan"}, {"status": "no_plan"}]
    outcome = natural_attribution(items, decisions, ledger, [blocked] * 3, [hold] * 3, oracle)
    assert outcome["source_grammar"] == outcome["budget"] == outcome["no_rule"] == 1
