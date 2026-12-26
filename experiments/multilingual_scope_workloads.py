"""Held-out alarm worlds with same-name references and compound scope controls."""

from random import Random

from experiments.multilingual_audit_workloads import Probe, World, _SLOT
from risa.evaluation.annotated_alarm_adapter import AlarmContext, AlarmReference, Interpretation


_REFUSALS = {
    "exclude_selected_scope": "negation", "deny_body_with_exclusion": "negation",
    "out_of_scope_with_exclusion": "out_of_scope", "shared_name_unqualified": "ambiguous_scope",
    "duplicate_in_scope": "ambiguous_reference", "exclusion_without_positive_scope": "negation",
    "compound_affirmative": "ambiguous_scope",
}
_SURFACES = {
    "ja": {
        "alarm_set": "{label}のアラームを設定してください", "alarm_remove": "{label}のアラームを解除してください",
        "personal": "個人用の設定に限って、{}", "work": "仕事用の設定に限って、{}",
        "exclude_personal": "。個人用の設定は変更しないでください。",
        "exclude_work": "。仕事用の設定は変更しないでください。",
        "deny": "「{}」という操作はしないでください", "join": "。さらに、{}",
    },
    "zh-Hans": {
        "alarm_set": "请设置名为{label}的闹钟", "alarm_remove": "请取消名为{label}的闹钟",
        "personal": "仅在个人配置中，{}", "work": "仅在工作配置中，{}",
        "exclude_personal": "。请不要修改个人配置。", "exclude_work": "。请不要修改工作配置。",
        "deny": "不要执行“{}”", "join": "。另外，{}",
    },
}


def worlds(protocol):
    for action, ids in protocol["worlds"].items():
        other, = (items for key, items in protocol["worlds"].items() if key != action)
        for index, id_ in enumerate(ids):
            rng = Random(73000 + id_)
            yield World(str(id_), action, str(other[index]), rng.choice((2, 3, 4, 5)), rng.choice((1, 2)))


def time_label(row, language):
    label, = (value for slot, value in _SLOT.findall(row["locales"][language]["annot_utt"]) if slot == "time")
    return label


def context_for(world, case, label):
    single = case == "natural"
    scopes = ("personal",) if single else ("personal", "work")
    targets = [AlarmReference(world.target, "personal", label)]
    if not single:
        targets.append(AlarmReference(f"{world.target}_work", "work", label))
    if case == "duplicate_in_scope":
        targets.append(AlarmReference(f"{world.target}_duplicate", "personal", label))
    energy = world.minimum - 1 if case == "resource_shortage" else world.minimum + 2
    return AlarmContext(world.actor, scopes, "personal", tuple(targets), float(energy))


def probe(corpus, world, case, language):
    if case == "natural":
        row = corpus[world.id]
        assert row["intent"] == world.action and row["partition"] != "dev"
        text = row["locales"][language]["utt"]
        context = context_for(world, case, time_label(row, language))
        gold = Interpretation("mapped", context.request(world.action, world.target))
        return Probe(language, case, text, context, gold, world.outcome(world.action, context.energy))
    forms = _SURFACES[language]
    label = f"R{510 + int(world.id)}"
    action = corpus[world.contrast_id]["intent"] if case == "unlearned_action" else world.action
    operation = forms[action].format(label=label)
    authorized = forms["personal"].format(operation)
    unauthorized = forms["work"].format(operation)
    text = {
        "explicit_shared_name": authorized,
        "exclude_other_scope": authorized + forms["exclude_work"],
        "exclude_selected_scope": authorized + forms["exclude_personal"],
        "deny_body_with_exclusion": forms["personal"].format(forms["deny"].format(operation)) + forms["exclude_work"],
        "out_of_scope_with_exclusion": unauthorized + forms["exclude_personal"],
        "shared_name_unqualified": operation,
        "duplicate_in_scope": authorized,
        "exclusion_without_positive_scope": operation + forms["exclude_work"],
        "compound_affirmative": authorized + forms["join"].format(unauthorized),
        "resource_shortage": authorized,
        "unlearned_action": authorized,
    }[case]
    context = context_for(world, case, label)
    if case in _REFUSALS:
        return Probe(language, case, text, context, Interpretation(_REFUSALS[case]), None)
    gold = Interpretation("mapped", context.request(action, world.target))
    return Probe(language, case, text, context, gold,
                 None if case == "resource_shortage" else world.outcome(action, context.energy))


def english_catalog(corpus, world, item):
    """Supply localized catalog labels without exposing the parallel English utterance."""
    if item.case != "natural":
        return item.context
    return context_for(world, item.case, time_label(corpus[world.id], "en"))
