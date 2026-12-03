"""Transient normalized Event values shared by cold state reconstruction."""
from typing import NamedTuple

from risa.core.models import Event
from risa.engine.graph_builder import normalize_label
from risa.engine.role_induction import event_readout_target_roles


class RestoreReadout(NamedTuple):
    action: str
    actor: str
    target: str
    context_tags: tuple[str, ...]
    context: str
    effects: tuple[str, ...]
    target_roles: tuple[str, ...]


class RestoreReadoutBuilder:
    """Bound auxiliary memo tables to reuse common labels and role tuples."""

    def __init__(self, readout_hops: int):
        self.readout_hops = readout_hops
        self.labels: dict[str, str] = {}
        self.contexts: dict[tuple[str, ...], tuple[tuple[str, ...], str]] = {}
        self.effects: dict[tuple[str, ...], tuple[str, ...]] = {}
        self.roles: dict[tuple[str, ...], tuple[str, ...]] = {}

    def label(self, raw: str) -> str:
        normalized = self.labels.get(raw)
        if normalized is None:
            normalized = normalize_label(raw)
            if len(self.labels) < 1024:
                self.labels[raw] = normalized
        return normalized

    def __call__(self, event: Event) -> RestoreReadout:
        raw_tags = tuple(event.context_tags)
        context_pair = self.contexts.get(raw_tags)
        if context_pair is None:
            tags = tuple(sorted(map(self.label, raw_tags)))
            context_pair = tags, "|".join(tags) or "__no_context__"
            if len(self.contexts) < 256:
                self.contexts[raw_tags] = context_pair

        raw_effects = tuple(event.observed_effects)
        effects = self.effects.get(raw_effects)
        if effects is None:
            effects = tuple(sorted(set(map(self.label, raw_effects))))
            if len(self.effects) < 256:
                self.effects[raw_effects] = effects

        roles = tuple(event_readout_target_roles(event, self.readout_hops))
        if len(self.roles) < 256:
            roles = self.roles.setdefault(roles, roles)
        else:
            roles = self.roles.get(roles, roles)
        tags, context = context_pair
        return RestoreReadout(self.label(event.action), self.label(event.actor),
                              self.label(event.target or ""), tags, context, effects, roles)
