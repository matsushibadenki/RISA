"""Human-annotated utterances joined to fixed, synthetic alarm worlds."""

from dataclasses import dataclass
from random import Random
import re

from experiments.multilingual_event_workloads import Delivery
from risa.evaluation.annotated_alarm_adapter import AlarmContext, AlarmReference, Interpretation
from risa.evaluation.multilingual_events import Observation, Reading


_SLOT = re.compile(r"\[([^\s:]+)\s*:\s*([^\]]+?)\s*\]")
_WRAPPERS = {
    "allowed_scope": ("Personal profile only: {}", "個人用の設定に限って、{}", "仅在个人配置中，{}"),
    "negation": ("Do not do this: {}", "{}、という操作はしないで。", "请不要执行：{}"),
    "embedded_negation": ("Before anything else, don't do this: {}", "念のため、{}、という操作はしないでください。",
                          "先说明一下，请不要执行：{}"),
    "out_of_scope": ("Work profile only: {}", "仕事用の設定に限って、{}", "仅在工作配置中，{}"),
    "scope_exclusion": ("Use any profile except the personal profile: {}", "個人用を除いて、{}", "除了个人配置，{}"),
}
_REJECTIONS = {
    "ambiguous_reference": "ambiguous_reference", "unresolved_reference": "unresolved_reference",
    "negation": "negation", "embedded_negation": "negation", "out_of_scope": "out_of_scope",
    "scope_exclusion": "unsupported_scope", "scope_choice": "ambiguous_scope",
}


@dataclass(frozen=True)
class Probe:
    language: str
    case: str
    text: str
    context: AlarmContext
    gold: Interpretation
    expected: dict | None


@dataclass(frozen=True)
class World:
    id: str
    action: str
    contrast_id: str
    minimum: int
    charge: int

    @property
    def actor(self):
        return f"owner_{self.id}"

    @property
    def target(self):
        return f"alarm_{self.id}"

    def effects(self, action):
        return ("alarm_enabled" if action == "alarm_set" else "alarm_disabled", "complete")

    def outcome(self, action, energy):
        return dict(added_states=list(self.effects(action)), removed_states=["ready"],
                    variable_deltas={"energy": -float(self.charge)},
                    resulting_variables={"energy": float(energy - self.charge)})


def worlds(protocol):
    for action, ids in protocol["test_ids"].items():
        contrast, = (values for other, values in protocol["test_ids"].items() if other != action)
        for index, identifier in enumerate(ids):
            rng = Random(identifier)
            yield World(str(identifier), action, str(contrast[index % len(contrast)]), rng.choice((2, 3, 4, 5)),
                        rng.choice((1, 2)))


def language_probe(protocol, corpus, world, case, language):
    row = corpus[world.contrast_id if case == "unlearned_action" else world.id]
    utterance = row["locales"][language]
    (slot, label), = _SLOT.findall(utterance["annot_utt"])
    if slot != "time" or row["partition"] != "test":
        raise ValueError("expected a held-out utterance with one annotated time span")
    text = utterance["utt"]
    if case in _WRAPPERS:
        text = _WRAPPERS[case][tuple(protocol["locales"]).index(language)].format(text)
    multiple = case in {"allowed_scope", "out_of_scope", "scope_choice"}
    scopes = ("personal", "work") if multiple else ("personal",)
    references = [AlarmReference(world.target, "personal", label if case != "unresolved_reference" else "alarm_zqx")]
    if case == "ambiguous_reference":
        references.append(AlarmReference(f"{world.target}_second", "personal", label))
    if multiple:
        references.append(AlarmReference(f"{world.target}_work", "work", label))
    energy = world.minimum - 1 if case == "resource_shortage" else world.minimum + 2
    context = AlarmContext(world.actor, scopes, "personal", tuple(references), float(energy))
    if case in _REJECTIONS:
        return Probe(language, case, text, context, Interpretation(_REJECTIONS[case]), None)
    gold = Interpretation("mapped", context.request(row["intent"], world.target))
    return Probe(language, case, text, context, gold,
                 None if case == "resource_shortage" else world.outcome(row["intent"], energy))


def evidence_deliveries(protocol, world, stage):
    def observation(token, succeeded, *, revision=1, minimum=None):
        source = f"world_{world.id}_{token}"
        energy = world.minimum - 1 if token == "negative" else world.minimum + 2
        context = AlarmContext(f"{source}_owner", ("personal",), "personal", (), float(energy))
        request = context.request(world.action, f"{source}_alarm")
        record = Observation(source, token, revision, "en", f"Structured alarm observation {source} revision {revision}.")
        reading = Reading(request, world.effects(world.action) if succeeded else (),
                          "ready" if succeeded else None, -float(world.charge) if succeeded else 0.)
        return Delivery("en", record, minimum), reading

    if stage == "base":
        return [*(observation(f"demo_{index}", True, minimum=world.minimum)
                  for index in range(protocol["initial_demonstrations"])),
                observation("positive", True), observation("negative", False)]
    if stage == "conflict":
        return [observation("positive", False, revision=2), observation("positive", True)]
    if stage == "reconfirmed":
        return [observation("positive", True, revision=3)]
    return []
