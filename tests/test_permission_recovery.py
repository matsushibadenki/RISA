import json

from experiments.permission_recovery_evaluation import MANIFEST, evaluate_world, read_protocol


def test_recovery_requires_both_edges_and_rebuild_removes_invalid_table_support():
    protocol = json.loads(MANIFEST.read_text())
    protocol["query_rounds"] = [1]
    scene = read_protocol(MANIFEST.with_name(protocol["scene_manifest"]), protocol["scene_sha256"])
    base = read_protocol(MANIFEST.with_name(scene["base_manifest"]), scene["base_sha256"])
    rows = evaluate_world(protocol, scene, base, "permit", protocol["seeds"][0])
    arms = {row["arm"]: row for row in rows}
    for name in ("audit", "correlated", "one_edge"):
        assert arms[name]["quality"]["solved"] == 12
        assert arms[name]["quality"]["false_accepts"] == 0
    for name in ("both_edges", "both_edges_cached", "rebuild", "table_rebuild"):
        assert arms[name]["quality"]["solved"] == 24
        assert arms[name]["quality"]["false_accepts"] == 0
        assert arms[name]["quality"]["invalid_plans"] == 0
    uncached, cached = arms["both_edges"], arms["both_edges_cached"]
    assert cached["acquired"] == arms["correlated"]["acquired"] == 10
    assert arms["one_edge"]["acquired"] == 6
    assert cached["planner_calls"] < uncached["planner_calls"]
    assert cached["validation"] == uncached["validation"]
    assert cached["quality"]["snapshot_sha256"] == uncached["quality"]["snapshot_sha256"]
    assert arms["table_append"]["quality"]["false_accepts"] == 6
    assert arms["rebuild"]["excluded"] == arms["table_rebuild"]["excluded"] == 4
    assert arms["table_rebuild"]["schedule"][0]["queries"] == 168
