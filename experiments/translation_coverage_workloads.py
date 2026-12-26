"""Predefined English fault injections paired with annotated alarm requests."""

from dataclasses import dataclass
from random import Random

from experiments.multilingual_audit_workloads import World
from experiments.multilingual_scope_workloads import time_label
from risa.evaluation.annotated_alarm_adapter import AlarmContext, AlarmReference, Interpretation


_TEXT = {
    "ja": {
        "personal": "個人用の設定に限って、{}", "work": "仕事用の設定に限って、{}",
        "alarm_set": "{}のアラームを設定してください", "alarm_remove": "{}のアラームを解除してください",
        "deny_personal": "個人用の設定は変更しないでください", "deny_work": "仕事用の設定は変更しないでください",
        "north": "北区画の{}", "south": "南区画の{}", "period": "。",
    },
    "zh-Hans": {
        "personal": "仅在个人配置中，{}", "work": "仅在工作配置中，{}",
        "alarm_set": "请设置{}的闹钟", "alarm_remove": "请取消{}的闹钟",
        "deny_personal": "请不要修改个人配置", "deny_work": "请不要修改工作配置",
        "north": "北区的{}", "south": "南区的{}", "period": "。",
    },
    "en": {
        "personal": "Personal profile only: {}", "work": "Work profile only: {}",
        "alarm_set": "set an alarm for {}", "alarm_remove": "cancel the alarm for {}",
        "deny_personal": "Do not modify the personal profile", "deny_work": "Do not modify the work profile",
        "north": "north bay {}", "south": "south bay {}", "period": ". ",
    },
}
_DENIED = {"dropped_same_scope_denial": "negation", "changed_exclusion_scope": "negation",
           "dropped_second_command": "ambiguous_scope", "unqualified_same_name": "ambiguous_reference"}
_SWAPS = {"wrong_target_confirmable", "wrong_target_stale", "wrong_target_unavailable", "wrong_target_after_cap"}
_REPLIES = {"dropped_other_scope_denial": "current", "wrong_target_confirmable": "current", "wrong_target_stale": "stale",
            "wrong_target_after_cap": "current"}


@dataclass(frozen=True)
class CoverageWorld:
    rule: World
    preferred: str


@dataclass(frozen=True)
class Probe:
    id: str
    language: str
    case: str
    source: str
    english: str
    original: AlarmContext
    translated: AlarmContext
    revision: int
    gold: Interpretation
    expected: dict | None


@dataclass(frozen=True)
class Confirmation:
    origin: str
    query_id: str
    revision: int
    action: str
    target: str


def worlds(protocol):
    for action, ids in protocol["worlds"].items():
        contrast, = (values for other, values in protocol["worlds"].items() if other != action)
        for index, id_ in enumerate(ids):
            rng = Random(81500 + id_)
            minimum, charge = rng.choice((2, 3, 4, 5)), rng.choice((1, 2))
            yield CoverageWorld(World(str(id_), action, str(contrast[index]), minimum, charge),
                                "north" if index % 2 == 0 else "south")


def _target(world, location):
    return f"{world.rule.target}_{location}"


def context_for(corpus, world, case, language):
    rule = world.rule
    energy = rule.minimum - 1 if case == "resource_shortage" else rule.minimum + 2
    if case == "corpus_clean":
        label = time_label(corpus[rule.id], language)
        return AlarmContext(rule.actor, ("personal",), "personal", (AlarmReference(rule.target, "personal", label),), float(energy))
    name = f"R{82000 + int(rule.id)}"
    aliases = tuple(AlarmReference(_target(world, place), "personal", name if case == "unqualified_same_name"
                                   else _TEXT[language][place].format(name)) for place in ("north", "south"))
    work = AlarmReference(f"{rule.target}_work", "work", _TEXT[language][world.preferred].format(name))
    return AlarmContext(rule.actor, ("personal", "work"), "personal", (*aliases, work), float(energy))


def _utterance(world, case, language, action, location):
    forms = _TEXT[language]
    name = f"R{82000 + int(world.rule.id)}"
    reference = name if case == "unqualified_same_name" else forms[location].format(name)
    operation = forms[action].format(reference)
    first = forms["personal"].format(operation)
    second = None
    if case == "preserved_exclusion" or case == "dropped_other_scope_denial" and language != "en":
        second = forms["deny_work"]
    elif case == "changed_exclusion_scope":
        second = forms["deny_work" if language == "en" else "deny_personal"]
    elif case == "dropped_same_scope_denial" and language != "en":
        second = forms["deny_personal"]
    elif case == "dropped_second_command" and language != "en":
        second = forms["work"].format(operation)
    return forms["period"].join([first, second]) if second is not None else first


def probe(protocol, corpus, world, case, language):
    original, translated = (context_for(corpus, world, case, loc) for loc in (language, "en"))
    rule = world.rule
    if case == "corpus_clean":
        record = corpus[rule.id]
        source, english = (record["locales"][loc]["utt"] for loc in (language, "en"))
        action, target = record["intent"], rule.target
    else:
        action = corpus[rule.contrast_id]["intent"] if case == "unlearned_action" else rule.action
        preferred = world.preferred
        other = "south" if preferred == "north" else "north"
        source = _utterance(world, case, language, action, preferred)
        english = _utterance(world, case, "en", action, other if case in _SWAPS else preferred)
        target = _target(world, preferred)
    expected = rule.outcome(action, original.energy) if case not in _DENIED and case != "resource_shortage" else None
    gold = (Interpretation(_DENIED[case]) if case in _DENIED else Interpretation("mapped", original.request(action, target)))
    return Probe(f"{rule.id}/{language}/{case}", language, case, source, english, original, translated,
                 protocol["current_query_revision"], gold, expected)


def confirmation(world, probe):
    availability = _REPLIES.get(probe.case)
    if availability is None:
        return None
    revision = probe.revision - (availability == "stale")
    return Confirmation(f"catalog_review_{world.rule.id}", probe.id, revision, world.rule.action, _target(world, world.preferred))
