import json

import pytest

from experiments.competing_signatures_evaluation import scene_deltas, validation_groups
from experiments.discovered_plan_evaluation import Case
from experiments.scene_views_evaluation import MANIFEST, evaluate_world
from risa.core.models import Event
from risa.core.state import RisaState


def test_scene_gain_requires_every_view_and_keeps_regressions():
    groups = [[0, 2], [1], [3, 4]]
    assert scene_deltas(groups, [1, 1, 0, 1, 0], [0, 0, 0, 0, 1]) == [0, 1, -1]


def test_scene_evidence_requires_separate_origins_and_preserves_joint_conditions():
    model = RisaState()
    model.events_by_id["e"] = Event(id="e", episode_id="train", action="run", timestamp=1, actor="a")
    query = dict(actor="a", target="b", start_states=["ready"], start_variables={"energy": 4})
    other = dict(query, start_states=["lamp", "ready"])
    panels = dict(development=[(0, Case("d1", "valid", query)), (0, Case("d2", "valid", other))],
                  final=[(0, Case("f1", "valid", query))])
    ids = dict(development=["dev", "dev"], final=["end"])
    assert validation_groups(model, panels, ids, {"lamp"}) == dict(development=[[0, 1]], final=[[0]])
    for overlap in ("dev", "d1", "train", "e"):
        with pytest.raises(ValueError, match="overlapping"):
            validation_groups(model, panels, dict(ids, final=[overlap]), {"lamp"})
    with pytest.raises(ValueError, match="disagree"):
        validation_groups(model, panels, ids, set())
    for field, value in (("target", "a"), ("start_variables", {"energy": 3}), ("start_states", ["lamp"])):
        panels["development"][1] = 0, Case("d2", "valid", dict(other, **{field: value}))
        with pytest.raises(ValueError, match="disagree"):
            validation_groups(model, panels, ids, {"lamp"})


def test_repetition_does_not_buy_confidence_and_changed_indicator_exposes_proxy():
    protocol = json.loads(MANIFEST.read_text())
    base = json.loads(MANIFEST.with_name(protocol["base_manifest"]).read_text())
    protocol["positive_scenes_per_signature_per_partition"] = [3, 5]
    for proxy in (False, True):
        rows = evaluate_world(protocol, base, "permit", protocol["seeds"][0], proxy)
        arms = {(row["positives"], row["mode"]): row for row in rows}
        paired, reused = arms[5, "paired"], arms[5, "paired_reuse"]
        assert paired["validation"] == reused["validation"]
        assert paired["quality"]["snapshot_sha256"] == reused["quality"]["snapshot_sha256"]
        assert paired["planner_calls"] > reused["planner_calls"] > paired["planner_calls"] / 2
        assert reused["quality"]["false_accepts"] == 0
        if proxy:
            assert arms[5, "copy_grouped"]["quality"]["false_accepts"] == 4
            assert reused["quality"]["solved"] == 8
            assert reused["adopted"] == 2
        else:
            assert arms[3, "copy_rows"]["adopted"] == 4
            assert arms[3, "copy_grouped"]["adopted"] == arms[3, "single"]["adopted"] == 0
            assert reused["quality"]["solved"] == arms[0, "table"]["quality"]["solved"] == 16
            assert reused["adopted"] == 4
