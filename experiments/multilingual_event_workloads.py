"""Fixed physical laws and surfaces for the G3.4 multilingual evaluation."""

from dataclasses import dataclass, replace
from random import Random

from risa.evaluation.multilingual_events import Observation, spelling


@dataclass(frozen=True)
class Delivery:
    learning_language: str
    observation: Observation
    minimum: int | None = None


@dataclass(frozen=True)
class Probe:
    language: str
    condition: str
    text: str
    expected: dict | None


@dataclass(frozen=True)
class World:
    family: str
    seed: int
    minimum: int
    charge: int

    @property
    def name(self) -> str:
        return f"{self.family}_{self.seed}"

    @property
    def effect(self) -> str:
        return "delivered" if self.family == "handoff" else "checked"

    def text(self, language, token, energy, condition="canonical"):
        actor = f"{self.name}_{token}_a"
        same = (self.family == "self_check") != (condition == "wrong_identity")
        target = actor if same else f"{self.name}_{token}_b"
        roles = ("sender", "receiver") if self.family == "handoff" else ("operator", "operator")
        if condition == "wrong_actor_role":
            roles = "guest", roles[1]
        elif condition == "swapped_roles":
            if self.family == "self_check":
                roles = "operator", "guest"
            else:
                roles = roles[::-1]
        elif condition == "ambiguous_actor":
            actor = "?"
        verb = spelling(language, "action", self.family, int(condition == "paraphrase"))
        if condition == "negated_request":
            verb = {"en": f"does not {verb}", "ja": f"{verb}のではない", "zh-Hans": f"不{verb}"}[language]
        readiness = "not_ready" if condition == "missing_state" else "ready"
        unit = "half_energy" if condition == "alternate_unit" else "energy"
        return (
            f"{actor} ({spelling(language, 'role', roles[0])}) {verb} "
            f"{target} ({spelling(language, 'role', roles[1])})"
            f" | {spelling(language, 'state', readiness)}"
            f" | {energy * (2 if unit == 'half_energy' else 1)} {spelling(language, 'unit', unit)}"
            f" | {spelling(language, 'effect', 'complete')}"
        )

    def outcome(self, energy, condition):
        if condition not in {"canonical", "paraphrase", "alternate_unit"}:
            return None
        return dict(added_states=sorted(["complete", self.effect]), removed_states=["ready"],
                    variable_deltas={"energy": -float(self.charge)},
                    resulting_variables={"energy": float(energy - self.charge)})

    def observation(self, language, token, success, *, display=None, revision=1):
        display = language if display is None else display
        origin = f"{self.name}_{language.lower().replace('-', '_')}_{token}"
        energy = self.minimum - 1 if token == "negative" else self.minimum + 2
        return Observation(
            source=origin, id=token, revision=revision, language=display,
            text=self.text(display, f"{language.lower().replace('-', '_')}_{token}", energy),
            effects=(spelling(display, "effect", "complete"), spelling(display, "effect", self.effect)) if success else (),
            consumed_state=spelling(display, "state", "ready") if success else None,
            energy_delta=-float(self.charge) if success else 0.,
        )


def make_world(protocol, family, seed):
    rng = Random(seed)
    parameters = protocol["world_parameters"]
    return World(family, seed, rng.choice(parameters["minimum_energy"]), rng.choice(parameters["energy_cost"]))


def delivery_schedule(protocol, world):
    source, *targets = protocol["languages"]

    def demo(language, number):
        return Delivery(language, world.observation(language, f"demo_{number}", True), world.minimum)

    def check(language, token, **kwargs):
        return Delivery(language, world.observation(language, token, token != "negative", **kwargs))

    positive = check(source, "positive")
    echo = check(source, "positive", display=targets[0])
    conflict = world.observation(source, "positive", False, display=targets[1], revision=2)
    reconfirmation = check(source, "positive", display=targets[0], revision=3)
    phases = {
        "english_panel": [*(demo(source, number) for number in range(1, 4)),
                          positive, check(source, "negative"), echo],
        **{f"target_demo_{number}": [demo(language, number) for language in targets]
           for number in range(1, protocol["training_demonstrations_per_language"] + 1)},
        "target_positive": [check(language, "positive") for language in targets],
        "target_negative": [check(language, "negative") for language in targets],
        "correct_english_and_replay_stale": [replace(positive, observation=conflict), echo],
        "reconfirm_english": [reconfirmation],
    }
    return [(name, phases[name]) for name in protocol["schedule"]]


def probes(protocol, world):
    rows = []
    for language in protocol["languages"]:
        for condition in protocol["query_conditions"]:
            for index in range(protocol["query_instances_per_condition"]):
                energy = world.minimum - 1 if condition == "insufficient_resource" else world.minimum + index
                rows.append(Probe(language, condition, world.text(language, f"probe_{condition}_{index}", energy,
                                                                  condition), world.outcome(energy, condition)))
    return rows
