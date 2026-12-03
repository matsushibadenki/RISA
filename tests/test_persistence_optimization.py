import json
from pathlib import Path
from unittest.mock import patch

import pytest

from risa.core.models import Event, Node, PredictionQuery
from risa.core.state import RisaState
from risa.engine import persistence
from risa.engine.predictor import predict_next_effect
from risa.engine.runtime import train_events
from experiments.references.persistence_before_20261007 import save_state as save_before


def example_state():
    state = RisaState()
    train_events(state, [Event('一', 1, 'robot', 'start', observed_effects=['ready']),
                         Event('二', 2, 'robot', 'finish', observed_effects=['done'])])
    state.graph.add_or_update_node(Node(id='state:unicode', kind='state', label='日本語 / 简体中文 / English',
                                       attributes={'key': [True, None, 3.5, 'line\nquote"']}))
    return state


def test_exact_bytes_and_predictions_match_baseline(tmp_path):
    state = example_state()
    source = state.to_dict()
    save_before(state, tmp_path / 'before')
    persistence.save_state(state, tmp_path / 'after', pretty=True)
    assert (tmp_path / 'after/state.json').read_bytes() == (tmp_path / 'before/state.json').read_bytes()
    assert state.to_dict() == source
    restored = persistence.load_state(tmp_path / 'after')
    for action in ('start', 'finish', 'unknown'):
        query = PredictionQuery(actor='robot', action=action)
        assert predict_next_effect(restored, query) == predict_next_effect(state, query)


@pytest.mark.skipif(json.encoder.c_make_encoder is None, reason='optional CPython encoder is unavailable')
def test_compact_save_uses_optimized_encoder_without_python_fragment_walk(tmp_path):
    state = RisaState()
    for i in range(500):
        state.graph.add_or_update_node(Node(id=f'n{i}', kind='entity', label='x' * 100))
    with patch.object(json.encoder, '_make_iterencode', side_effect=AssertionError('Python fragment walk')):
        persistence.save_state(state, tmp_path)
    assert len(persistence.load_state(tmp_path).graph.nodes_by_id) == 500


def test_invalid_snapshot_preserves_primary_and_backup(tmp_path):
    state = example_state()
    persistence.save_state(state, tmp_path)
    persistence.save_state(state, tmp_path)
    primary = (tmp_path / 'state.json').read_bytes()
    backup = (tmp_path / 'state.json.bak').read_bytes()
    state.target_role_readout_hops = 3
    with pytest.raises(ValueError):
        persistence.save_state(state, tmp_path)
    assert (tmp_path / 'state.json').read_bytes() == primary
    assert (tmp_path / 'state.json.bak').read_bytes() == backup
    assert not list(tmp_path.glob('*.tmp'))


def test_encoding_failure_cleans_stage_and_preserves_primary(tmp_path):
    state = example_state()
    persistence.save_state(state, tmp_path)
    primary = (tmp_path / 'state.json').read_bytes()
    state.graph.get_node('state:unicode').attributes['unsupported'] = object()
    with pytest.raises(TypeError):
        persistence.save_state(state, tmp_path)
    assert (tmp_path / 'state.json').read_bytes() == primary
    assert not list(tmp_path.glob('*.tmp'))


def test_replace_failure_preserves_primary_and_cleans_stage(tmp_path):
    state = example_state()
    persistence.save_state(state, tmp_path)
    primary = (tmp_path / 'state.json').read_bytes()
    original_replace = persistence.os.replace
    def fail_primary(source, target):
        if Path(target).name == 'state.json':
            raise OSError('injected replace failure')
        return original_replace(source, target)
    with patch.object(persistence.os, 'replace', side_effect=fail_primary):
        with pytest.raises(OSError):
            persistence.save_state(state, tmp_path)
    assert (tmp_path / 'state.json').read_bytes() == primary
    assert not list(tmp_path.glob('*.tmp'))


def test_fsync_failure_leaves_existing_files_unchanged(tmp_path):
    state = example_state()
    persistence.save_state(state, tmp_path)
    primary = (tmp_path / 'state.json').read_bytes()
    with patch.object(persistence.os, 'fsync', side_effect=OSError('injected fsync failure')):
        with pytest.raises(OSError):
            persistence.save_state(state, tmp_path)
    assert (tmp_path / 'state.json').read_bytes() == primary
    assert not list(tmp_path.glob('*.tmp'))


def test_corrupt_primary_does_not_overwrite_verified_backup(tmp_path):
    state = example_state()
    persistence.save_state(state, tmp_path)
    persistence.save_state(state, tmp_path)
    backup = (tmp_path / 'state.json.bak').read_bytes()
    (tmp_path / 'state.json').write_text('{broken')
    persistence.save_state(state, tmp_path)
    assert (tmp_path / 'state.json.bak').read_bytes() == backup
    (tmp_path / 'state.json').write_text('{broken again')
    assert persistence.load_state(tmp_path).events_by_id.keys() == state.events_by_id.keys()




def test_compact_default_preserves_all_json_values_and_is_smaller(tmp_path):
    state = example_state()
    persistence.save_state(state, tmp_path / 'compact')
    persistence.save_state(state, tmp_path / 'pretty', pretty=True)
    compact = (tmp_path / 'compact/state.json').read_text()
    pretty = (tmp_path / 'pretty/state.json').read_text()
    assert json.loads(compact) == json.loads(pretty)
    assert len(compact) < len(pretty)
    assert '\n' not in compact
    assert persistence.load_state(tmp_path / 'compact').to_dict() == persistence.load_state(tmp_path / 'pretty').to_dict()


def test_backup_keeps_legacy_pretty_bytes_when_new_primary_is_compact(tmp_path):
    state = example_state()
    save_before(state, tmp_path)
    previous = (tmp_path / 'state.json').read_bytes()
    persistence.save_state(state, tmp_path)
    assert (tmp_path / 'state.json.bak').read_bytes() == previous
    assert json.loads(previous) == json.loads((tmp_path / 'state.json').read_bytes())


def test_loaded_snapshot_cache_skips_revalidating_only_matching_backup(tmp_path):
    state = example_state()
    persistence.save_state(state, tmp_path)
    previous = (tmp_path / "state.json").read_bytes()
    cache = persistence.SnapshotValidationCache()
    loaded = persistence.load_state(tmp_path, validation_cache=cache)
    loaded.events_by_id["一"].target = "corrected"
    profile = {}
    persistence.save_state(loaded, tmp_path, validation_cache=cache, profile=profile)
    assert "new_restore" in profile
    assert "backup_hit" in profile and "backup_restore" not in profile
    assert (tmp_path / "state.json.bak").read_bytes() == previous

    current = (tmp_path / "state.json").read_bytes()
    unchanged = {}
    persistence.save_state(loaded, tmp_path, validation_cache=cache, profile=unchanged)
    assert "new_hit" in unchanged and "backup_hit" in unchanged
    assert (tmp_path / "state.json").read_bytes() == current
    assert (tmp_path / "state.json.bak").read_bytes() == current

    external = json.dumps(json.loads(current), sort_keys=True, indent=2).encode("utf-8")
    (tmp_path / "state.json").write_bytes(external)
    changed = {}
    persistence.save_state(loaded, tmp_path, validation_cache=cache, profile=changed)
    assert "backup_restore" in changed and "backup_hit" not in changed
    assert (tmp_path / "state.json.bak").read_bytes() == external

    (tmp_path / "state.json").write_text("{broken")
    corrupt = {}
    persistence.save_state(loaded, tmp_path, validation_cache=cache, profile=corrupt)
    assert "backup_hit" not in corrupt and "backup_decode" in corrupt
    assert (tmp_path / "state.json.bak").read_bytes() == external
    assert persistence.load_state(tmp_path).to_dict() == loaded.to_dict()


def test_failed_cached_save_does_not_promote_unwritten_bytes(tmp_path):
    cache = persistence.SnapshotValidationCache()
    state = example_state()
    persistence.save_state(state, tmp_path, validation_cache=cache)
    primary = (tmp_path / "state.json").read_bytes()
    state.events_by_id["一"].target = "different"
    with patch.object(persistence.os, "fsync", side_effect=OSError("injected fsync failure")):
        with pytest.raises(OSError):
            persistence.save_state(state, tmp_path, validation_cache=cache)
    assert (tmp_path / "state.json").read_bytes() == primary
    profile = {}
    persistence.save_state(state, tmp_path, validation_cache=cache, profile=profile)
    assert "new_restore" in profile and "backup_hit" in profile


def test_shared_restore_preserves_duplicate_event_ids_and_bucket_order():
    first = Event("duplicate", 1, " Actor ", "Do Work", target=" First ",
                  before_state_observed=True, target_roles=["Unit", " Unit "],
                  context_tags=["Inside", " inside "], observed_effects=["Done", " DONE "])
    second = Event("duplicate", 1, " Actor ", "Do Work", target="Second",
                   before_state_observed=True, target_roles=["Other"],
                   context_tags=["Inside"], observed_effects=["Later"])
    third = Event("silent", 0, "actor", "Do Work", target="first",
                  before_state_observed=True, target_roles=["Unit"])
    data = {"events": {"z-key": first.to_dict(), "a-key": second.to_dict(), "no-effect": third.to_dict()},
            "candidate_evaluations": {}}
    separate = RisaState.from_dict(data, _share_event_readouts=False)
    shared = RisaState.from_dict(data)
    assert shared.event_order == separate.event_order == ["silent", "duplicate", "duplicate"]
    assert shared.evidence_index == separate.evidence_index
    assert shared.evidence_index["applicability:do_work"] == ["duplicate", "silent"]
    assert shared.activation_index == separate.activation_index
    assert shared.action_target_role_context_effect_counts == separate.action_target_role_context_effect_counts
    assert shared.to_dict() == separate.to_dict()
