"""Controlled multilingual input for G3.4's structured Event experiments."""

from dataclasses import dataclass
from math import isfinite
import re

from risa.core.models import Event, StateVariableSpec, TransitionApplication
from risa.engine.primitive_validation import PrimitiveValidationCase


# The order is English, Japanese, Simplified Chinese. The first spelling in
# each group is used by the controlled translator. All spellings can be read.
LANGUAGES = ("en", "ja", "zh-Hans")
_WORDS = {
    "action": {
        "handoff": (("hands off to", "passes to"), ("に引き渡す", "に手渡す"), ("交接给", "移交给")),
        "self_check": (("checks", "inspects"), ("を点検する", "を検査する"), ("检查", "检验")),
    },
    "role": {
        "sender": (("sender",), ("渡し手",), ("交接人",)),
        "receiver": (("receiver",), ("受け手",), ("接收人",)),
        "operator": (("operator",), ("作業者",), ("操作员",)),
        "guest": (("guest",), ("来客",), ("访客",)),
    },
    "state": {
        "ready": (("ready",), ("準備済み",), ("已就绪",)),
        "not_ready": (("not ready",), ("未準備",), ("未就绪",)),
    },
    "unit": {
        "energy": (("units",), ("単位",), ("单位",)),
        "half_energy": (("half-units",), ("半単位",), ("半单位",)),
    },
    "effect": {
        "complete": (("complete",), ("完了",), ("完成",)),
        "delivered": (("delivered",), ("引渡済み",), ("已交接",)),
        "checked": (("checked",), ("点検済み",), ("已检查",)),
    },
}
_UNITS = {"energy": 1.0, "half_energy": 0.5}
_CLAUSE = re.compile(r"([a-z][a-z0-9_]*) \(([^()]+)\) (.+?) ([a-z][a-z0-9_]*) \(([^()]+)\)")
_QUANTITY = re.compile(r"([0-9]{1,6}) (.+)")


class UnmappedText(ValueError):
    """The input cannot be mapped unambiguously in the controlled grammar."""


def spelling(language: str, field: str, meaning: str, variant: int = 0) -> str:
    return _WORDS[field][meaning][LANGUAGES.index(language)][variant]


@dataclass(frozen=True)
class Request:
    action: str
    goal: str
    actor: str
    target: str
    actor_role: str
    target_role: str
    states: tuple[str, ...]
    energy: float

    def planner_inputs(self) -> dict:
        return dict(actor=self.actor, target=self.target, actor_roles=[self.actor_role],
                    target_roles=[self.target_role], start_states=list(self.states),
                    start_variables={"energy": self.energy})


@dataclass(frozen=True)
class Observation:
    source: str
    id: str
    revision: int
    language: str
    text: str
    effects: tuple[str, ...] = ()
    consumed_state: str | None = None
    energy_delta: float = 0.0

    def __post_init__(self) -> None:
        if (not self.source or not self.id or "/" in self.source or "/" in self.id
                or type(self.revision) is not int or self.revision < 1):
            raise ValueError("an observation needs a source, identifier and positive revision")


@dataclass(frozen=True)
class Reading:
    request: Request
    effects: tuple[str, ...]
    consumed_state: str | None
    energy_delta: float

    def __post_init__(self) -> None:
        if not isfinite(self.energy_delta) or self.request.energy + self.energy_delta < 0:
            raise UnmappedText("invalid observed resource change")
        if self.consumed_state is not None and self.consumed_state not in self.request.states:
            raise UnmappedText("consumed state was not observed before the action")
        if not self.effects and (self.consumed_state is not None or self.energy_delta):
            raise UnmappedText("failed reading contains a state change")

    def event(self, observation: Observation, *, timestamp: int, minimum_energy: float) -> Event:
        if not self.effects or not 0 <= minimum_energy <= self.request.energy:
            raise ValueError("a demonstration needs a successful result and a valid prerequisite")
        request = self.request
        return Event(
            id=f"{observation.source}/{observation.id}", source=observation.source,
            episode_id=f"{observation.source}/{observation.id}", timestamp=timestamp,
            actor=request.actor, target=request.target, action=request.action,
            actor_roles=[request.actor_role], target_roles=[request.target_role],
            preconditions=list(request.states), observed_states_before=list(request.states),
            before_state_observed=True, observed_effects=list(self.effects),
            consumed_states=[self.consumed_state] if self.consumed_state else [],
            numeric_preconditions={"energy": float(minimum_energy)},
            state_variable_deltas={"energy": self.energy_delta},
            state_variable_specs={"energy": StateVariableSpec("unit", 0, None)},
        )

    def validation_case(self) -> PrimitiveValidationCase:
        request = self.request
        removed = [self.consumed_state] if self.consumed_state else []
        application = None
        if self.effects:
            application = TransitionApplication(
                added_states=list(self.effects), removed_states=removed,
                resulting_states=sorted((set(request.states) - set(removed)) | set(self.effects)),
                variable_deltas={"energy": self.energy_delta},
                resulting_variables={"energy": request.energy + self.energy_delta},
            )
        return PrimitiveValidationCase(
            request.actor, request.target, (request.actor_role,), (request.target_role,),
            request.states, (("energy", request.energy),), application, request.action,
        )


class MultilingualEventAdapter:
    """Parse a bounded grammar, optionally through a lossless English pivot."""

    def __init__(self, *, translate_first: bool = False) -> None:
        self.translate_first = translate_first
        self._lexicons = {
            language: {field: {word: meaning for meaning, versions in entries.items() for word in versions[index]}
                       for field, entries in _WORDS.items()}
            for index, language in enumerate(LANGUAGES)
        }

    def _meaning(self, language: str, field: str, word: str) -> str:
        try:
            return self._lexicons[language][field][word]
        except KeyError as error:
            raise UnmappedText(f"unknown {field} for {language}") from error

    def _fields(self, text: str) -> tuple[str, str, str, str, str, str, str, str, str]:
        fields = [field.strip() for field in text.split("|")]
        if len(fields) == 4:
            clause, state, quantity, goal = fields
            participants = _CLAUSE.fullmatch(clause)
            amount = _QUANTITY.fullmatch(quantity)
            if participants and amount:
                return (*participants.groups(), state, *amount.groups(), goal)
        raise UnmappedText("ambiguous participants or unsupported request format")

    def _english(self, language: str, field: str, word: str) -> str:
        return _WORDS[field][self._meaning(language, field, word)][0][0]

    def english_text(self, language: str, text: str) -> str:
        actor, actor_role, action, target, target_role, state, amount, unit, goal = self._fields(text)
        return (
            f"{actor} ({self._english(language, 'role', actor_role)}) "
            f"{self._english(language, 'action', action)} {target} ({self._english(language, 'role', target_role)})"
            f" | {self._english(language, 'state', state)}"
            f" | {amount} {self._english(language, 'unit', unit)} | {self._english(language, 'effect', goal)}"
        )

    def request(self, language: str, text: str) -> Request:
        if self.translate_first and language != "en":
            text, language = self.english_text(language, text), "en"
        actor, actor_role, action, target, target_role, state, amount, unit, goal = self._fields(text)
        states = ("ready",) if self._meaning(language, "state", state) == "ready" else ()
        return Request(
            self._meaning(language, "action", action), self._meaning(language, "effect", goal), actor, target,
            self._meaning(language, "role", actor_role), self._meaning(language, "role", target_role), states,
            int(amount) * _UNITS[self._meaning(language, "unit", unit)],
        )

    def _observation_meaning(self, language: str, field: str, word: str) -> str:
        if self.translate_first and language != "en":
            word, language = self._english(language, field, word), "en"
        return self._meaning(language, field, word)

    def reading(self, observation: Observation) -> Reading:
        language = observation.language
        effects = tuple(sorted({self._observation_meaning(language, "effect", word) for word in observation.effects}))
        consumed = observation.consumed_state
        return Reading(
            self.request(language, observation.text), effects,
            self._observation_meaning(language, "state", consumed) if consumed is not None else None,
            float(observation.energy_delta),
        )
