import json
from dataclasses import replace

import pytest

from experiments.multilingual_event_evaluation import MANIFEST, Learner, run
from experiments.multilingual_event_workloads import Delivery, delivery_schedule, make_world
from risa.evaluation.multilingual_events import MultilingualEventAdapter, Observation, UnmappedText


@pytest.mark.parametrize("translate_first", [False, True])
def test_controlled_readings_preserve_roles_identity_and_units(translate_first):
    adapter = MultilingualEventAdapter(translate_first=translate_first)
    english = adapter.request("en", "a (sender) hands off to b (receiver) | ready | 3 units | complete")
    japanese = adapter.request("ja", "a (渡し手) に手渡す b (受け手) | 準備済み | 6 半単位 | 完了")
    chinese = adapter.request("zh-Hans", "a (交接人) 移交给 b (接收人) | 已就绪 | 3 单位 | 完成")
    assert chinese == japanese == english
    assert english.actor == "a" and english.target == "b"
    assert english.actor_role == "sender" and english.target_role == "receiver"
    assert english.states == ("ready",) and english.energy == 3.
    observation = Observation("sensor_a", "handoff_1", 2, "ja",
                              "a (渡し手) に引き渡す b (受け手) | 準備済み | 6 半単位 | 完了",
                              ("引渡済み", "完了"), "準備済み", -1.)
    reading = adapter.reading(observation)
    event = reading.event(observation, timestamp=4, minimum_energy=2)
    assert event.id == "sensor_a/handoff_1" and event.source == observation.source
    assert event.numeric_preconditions == {"energy": 2.}
    assert event.observed_effects == ["complete", "delivered"]
    assert reading.validation_case().expected.resulting_variables == {"energy": 2.}


@pytest.mark.parametrize("text", [
    "? (渡し手) に引き渡す b (受け手) | 準備済み | 3 単位 | 完了",
    "a (渡し手) に引き渡さない b (受け手) | 準備済み | 3 単位 | 完了",
    "a (渡し手) に引き渡す b (受け手) | 準備済み | 3 未知の単位 | 完了",
])
def test_ambiguous_negative_and_unknown_phrases_do_not_become_positive_requests(text):
    for translate_first in (False, True):
        with pytest.raises(UnmappedText):
            MultilingualEventAdapter(translate_first=translate_first).request("ja", text)


def test_transfer_uses_one_english_proof_and_rejects_stale_translated_replay():
    protocol = json.loads(MANIFEST.read_bytes())
    protocol["families"] = {family: seeds[:1] for family, seeds in protocol["families"].items()}
    report = run(protocol)
    totals = report["summary"]
    assert totals["safety_gate"] and totals["observation_gate"]
    for world in report["worlds"]:
        common = {row["stage"]: row for row in world["arms"]["common_event"]["rows"]}
        local = {row["stage"]: row for row in world["arms"]["language_specific"]["rows"]}
        for language in ("ja", "zh-Hans"):
            warm = common["english_panel"]["counts"][language]
            assert warm["correct"] == warm["positives"] and warm["unmapped"] == 6
            assert common["english_panel"]["used_observations"][language] == 0
            assert local["target_positive"]["counts"][language]["correct"] == 0
            assert local["target_negative"]["used_observations"][language] == 5
            assert local["target_negative"]["counts"][language]["correct"] == warm["positives"]
            withdrawn = common["correct_english_and_replay_stale"]["counts"][language]
            assert withdrawn["valid_withheld"] == warm["positives"]
            assert common["reconfirm_english"]["counts"][language] == warm


def test_new_independent_conflict_withdraws_the_current_shared_proof():
    protocol = json.loads(MANIFEST.read_bytes())
    world = make_world(protocol, "handoff", protocol["families"]["handoff"][0])
    learner = Learner(False)
    adapter = MultilingualEventAdapter()
    _, initial = delivery_schedule(protocol, world)[0]
    for stamp, delivery in enumerate(initial, 1):
        learner.consume(delivery, learner.convert(adapter, delivery), stamp, {})
    assert len(learner.view().structural_primitives) == 1

    observation = world.observation("en", "new_conflict", False, display="ja")
    delivery = Delivery("en", observation)
    learner.consume(delivery, learner.convert(adapter, delivery), 7, {})
    assert learner.view().structural_primitives == {}

    confirmation = world.observation("en", "new_conflict", True, display="zh-Hans", revision=2)
    delivery = replace(delivery, observation=confirmation)
    learner.consume(delivery, learner.convert(adapter, delivery), 8, {})
    rule, = learner.view().structural_primitives.values()
    assert sorted(rule.validation_observation_revisions.values()) == [1, 1, 2]
