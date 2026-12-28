from zipfile import ZipFile

import pytest

from experiments.action_evidence_versions_evaluation import evaluate, frozen_inputs, initial_world, copy_initial, worlds
from experiments.confirmation_reuse_evaluation import restore, save
from experiments.confirmation_reuse_workloads import probes
from experiments.multilingual_event_evaluation import Learner
from experiments.translation_coverage_evaluation import text_digest
from risa.core.models import Edge, Event, StructuralPrimitive
from risa.core.state import RisaState
from risa.engine.persistence import SnapshotValidationCache
from risa.evaluation.checkpoint_evidence import ArchivedEvidence, build_archive, evidence_bytes, restore_native_query, state_bytes
from risa.evaluation.scoped_alarm_adapter import ScopedAlarmAdapter


def payload():
    state = RisaState(enable_candidate_discovery=False)
    state.events_by_id = {key: Event(id=key, actor="owner", action="alarm_set", target="alarm", timestamp=index,
                                    observed_effects=["complete"]) for index, key in enumerate(("来源/一", "source/2"))}
    state.primitive_validation_observations = {"review": {"revision": 2}}
    state.structural_primitives["rule"] = StructuralPrimitive(
        "rule", "transition", "joint", input_conditions={"process:alarm_set"}, output_state="complete",
        evidence_event_ids=set(state.events_by_id), validation_observation_revisions={"review": 2}, adopted=True,
    )
    return state.to_dict()


@pytest.mark.parametrize("change", (None, "missing_support", "stale_review"))
def test_native_projection_invalidates_pins_like_full_restore_without_constructing_events(change):
    data = payload()
    if change == "missing_support":
        del data["events"]["source/2"]
    if change == "stale_review":
        data["primitive_validation_observations"]["review"]["revision"] = 1
    full = RisaState.from_dict(data)
    projected, _ = restore_native_query(data, {})
    assert projected.structural_primitives["rule"].to_dict() == full.structural_primitives["rule"].to_dict()
    assert projected.events_by_id.loaded == 0
    assert projected.events_by_id["来源/一"].to_dict() == full.events_by_id["来源/一"].to_dict()
    assert projected.events_by_id.loaded == 1


def test_native_projection_restores_graph_on_the_first_successor_read(monkeypatch):
    from risa.core.graph_store import GraphStore

    data = payload()
    graph = GraphStore()
    graph.add_or_update_edge(Edge("process:alarm_set", "process:alarm_remove", "precedes"))
    data["graph"] = graph.to_compact_dict()
    original = GraphStore.from_dict
    calls = []

    def tracked(records):
        calls.append(records)
        return original(records)

    monkeypatch.setattr(GraphStore, "from_dict", staticmethod(tracked))
    state, _ = restore_native_query(data, {})
    assert data["graph"] not in calls
    assert state.graph.outgoing("process:alarm_set") == graph.outgoing("process:alarm_set")
    assert state.graph.outgoing("process:alarm_set") == graph.outgoing("process:alarm_set")
    assert calls.count(data["graph"]) == 1


def test_archive_checks_identity_and_defers_records_with_exact_native_expansion(tmp_path):
    evidence = {"training": {"来源/一": {"text": "来歴"}}, "validation": {}}
    native = {"state.json": state_bytes(payload()), "evidence.json": evidence_bytes(evidence)}
    for filename, raw in native.items():
        (tmp_path / filename).write_bytes(raw)
    identity = build_archive(tmp_path)
    with ZipFile(tmp_path / "query-evidence.zip") as archive:
        with pytest.raises(ValueError, match="identity"):
            ArchivedEvidence(archive, {**identity, "evidence.json": "old"})
        reader = ArchivedEvidence(archive, identity)
        state, sources = reader.query()
        startup_bytes = reader.bytes_read
        assert state.events_by_id.loaded == 0 and sources["training"].loaded == 0
        assert "来源/一" in state.events_by_id and reader.bytes_read == startup_bytes
        assert state.events_by_id["来源/一"].id == "来源/一" and sources["training"]["来源/一"] == {"text": "来歴"}
        assert reader.bytes_read > startup_bytes
        assert reader.native_files() == native


def test_projected_state_can_replay_frozen_confirmation_receipts(tmp_path):
    protocol, corpus = frozen_inputs()
    world = next(worlds(protocol))
    learner = copy_initial(initial_world(protocol, world))
    items = probes(protocol, corpus, world.inputs, "base")
    adapter = ScopedAlarmAdapter(allow_disjoint_exclusion=True)
    complete, ledger, decisions, _ = evaluate(learner, adapter, world, items, protocol, "selective_cold", {}, None, None, {})
    checkpoint = dict(inputs=text_digest(items), prior={}, acquired=ledger["acquired"], retained=ledger["retained"])
    cache = SnapshotValidationCache()
    save(learner, checkpoint, tmp_path, validation_cache=cache)
    full, restored = restore(tmp_path, checkpoint["inputs"])
    projected, projected_checkpoint = restore(tmp_path, checkpoint["inputs"], query_only=True)
    assert projected_checkpoint == restored == checkpoint
    identity = build_archive(tmp_path)
    with ZipFile(tmp_path / "query-evidence.zip") as archive:
        state, evidence = ArchivedEvidence(archive, identity).query()
        archived = Learner(False, state=state, evidence=evidence)
        for current in (full, projected, archived):
            replayed = evaluate(current, adapter, world, items, protocol, "selective_cold", restored["prior"], None,
                                None, {}, replay=restored["acquired"])
            assert replayed[:3] == (complete, ledger, decisions)

    primary = next(rule for rule in learner.view().structural_primitives.values()
                   if "process:alarm_set" in rule.input_conditions)
    learner.evidence["training"][min(primary.evidence_event_ids)]["observation"]["revision"] += 1
    prior = ledger["retained"]
    updated = evaluate(learner, adapter, world, items, protocol, "selective_cold", prior, None, None, {})
    assert updated[1]["expired"] > 0
    revised = dict(inputs=checkpoint["inputs"], prior=prior, acquired=updated[1]["acquired"], retained=updated[1]["retained"])
    second = tmp_path / "second"
    save(learner, revised, second, validation_cache=cache)
    assert (second / "state.json").read_bytes() == (tmp_path / "state.json").read_bytes()
    assert (second / "evidence.json").read_bytes() != (tmp_path / "evidence.json").read_bytes()
    query, restored = restore(second, checkpoint["inputs"], query_only=True)
    replayed = evaluate(query, adapter, world, items, protocol, "selective_cold", restored["prior"], None,
                        None, {}, replay=restored["acquired"])
    assert replayed[:3] == updated[:3]
