"""Independent alarm worlds and fixed confirmation/correction sequences."""

from dataclasses import dataclass, replace
from random import Random

from experiments.multilingual_audit_workloads import World, evidence_deliveries
from experiments.multilingual_scope_workloads import time_label
from experiments.translation_coverage_workloads import Confirmation, CoverageWorld, probe as coverage_probe
from risa.evaluation.annotated_alarm_adapter import Interpretation


@dataclass(frozen=True)
class ConfirmationWorld:
    id: str
    primary: World
    secondary: World
    preferred: str
    order: str
    traffic: str
    schedule: str


def worlds(protocol):
    for action, ids in protocol["worlds"].items():
        (other_action, contrast), = ((other, values) for other, values in protocol["worlds"].items() if other != action)
        for index, identifier in enumerate(ids):
            rng = Random(91600 + identifier)
            primary = World(str(identifier), action, str(contrast[index]), rng.choice((2, 3, 4, 5)), rng.choice((1, 2)))
            secondary = World(str(identifier), other_action, str(contrast[index]), rng.choice((2, 3, 4, 5)), rng.choice((1, 2)))
            yield ConfirmationWorld(str(identifier), primary, secondary, "north" if index % 2 == 0 else "south",
                                    *protocol["profiles"][index])


def _evidence_world(world, scope):
    rule = getattr(world, scope)
    return replace(rule, id=f"{world.id}_{scope}")


def deliveries(protocol, world, stage):
    if stage == "base":
        return [delivery for scope in ("primary", "secondary")
                for delivery in evidence_deliveries(protocol, _evidence_world(world, scope), "base")]
    if stage == "repeat":
        return []
    scope, change = stage.split("_", 1)
    return evidence_deliveries(protocol, _evidence_world(world, scope), change)


def probes(protocol, corpus, world, stage):
    schedule = protocol["schedules"][world.schedule]
    elapsed = schedule.index(stage)
    rotations = sum(tick in protocol["rotate_query_revisions_at"] for tick in schedule[:elapsed + 1])
    revision = 2 + rotations if world.traffic == "rotating" else 2
    inputs = []
    for case in protocol["order"][world.order]:
        for language in protocol["target_languages"]:
            rule = world.secondary if case.startswith("secondary_") else world.primary
            proxy = CoverageWorld(rule, world.preferred)
            if case in {"natural_parallel", "natural_confirm"}:
                item = coverage_probe({"current_query_revision": revision}, corpus, proxy, "corpus_clean", language)
                if case == "natural_confirm":
                    alias = time_label(corpus[world.id], "en")
                    if alias not in item.english:
                        raise ValueError("the held-out normalized time slot must be present in its English utterance")
                    item = replace(item, english=item.english.replace(alias, "unnamed-time", 1))
            else:
                origin = {"clean": "clean", "dropped_denial": "dropped_same_scope_denial"}.get(case, "wrong_target_confirmable")
                item = coverage_probe({"current_query_revision": revision}, corpus, proxy, origin, language)
                if case.endswith("shortage"):
                    original = replace(item.original, energy=float(rule.minimum - 1))
                    translated = replace(item.translated, energy=original.energy)
                    known = original.request(rule.action, item.gold.request.target)
                    item = replace(item, original=original, translated=translated, gold=Interpretation("mapped", known), expected=None)
            inputs.append(replace(item, id=f"{world.id}/{language}/{case}", case=case))
    return inputs


def confirmation(world, item):
    if item.case in {"early_unavailable", "natural_parallel", "dropped_denial"}:
        return None
    rule = world.secondary if item.case.startswith("secondary_") else world.primary
    target = rule.target if item.case == "natural_confirm" else f"{rule.target}_{world.preferred}"
    return Confirmation(f"catalog_review_{world.id}", item.id, item.revision, rule.action, target)
