"""Exact action-scoped evidence versions for explicitly reported edits."""

from dataclasses import dataclass
from hashlib import sha256
import json


@dataclass(frozen=True)
class EvidenceEdits:
    primitive_ids: tuple[str, ...] = ()
    event_ids: tuple[str, ...] = ()
    observation_ids: tuple[str, ...] = ()

    def references(self):
        return [(kind, key) for kind, ids in (("rule", self.primitive_ids), ("event", self.event_ids),
                                             ("observation", self.observation_ids)) for key in ids]


def _groups(rules):
    grouped = {}
    for key, rule in sorted(rules.items()):
        for condition in sorted(rule.input_conditions):
            if condition.startswith("process:"):
                grouped.setdefault(condition.removeprefix("process:"), []).append(key)
    return grouped


def _new_work(groups):
    return dict(actions=len(groups), rebuilt_actions=0, rules_read=0, support_reads=0, validation_reads=0)


def _read_action(ids, rules, read_proof, work, dependencies=None):
    work["rebuilt_actions"] += 1
    entries = []
    for key in ids:
        rule = rules[key]
        work["rules_read"] += 1
        work["support_reads"] += len(rule.evidence_event_ids)
        work["validation_reads"] += len(rule.validation_observation_revisions)
        if dependencies is not None:
            dependencies.add(("rule", key))
            dependencies.update(("event", eid) for eid in rule.evidence_event_ids)
            dependencies.update(("observation", oid) for oid in rule.validation_observation_revisions)
        entries.append((rule.to_dict(), read_proof(key)))
    raw = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return sha256(raw).hexdigest()


def full_action_evidence_versions(rules, read_proof):
    """Reference implementation, deriving every active action's exact version."""
    groups = _groups(rules)
    work = _new_work(groups)
    return {action: _read_action(ids, rules, read_proof, work) for action, ids in groups.items()}, work


def on_demand_action_evidence_versions(rules, read_proof):
    """Read exact proofs on request from one fixed view, without a prior index."""
    groups = _groups(rules)
    work = _new_work(groups)
    versions = {}

    def version_for(action):
        if action not in groups:
            return None
        if action not in versions:
            versions[action] = _read_action(groups[action], rules, read_proof, work)
        return versions[action]

    return version_for, work


class ActionEvidenceVersions:
    """Reuse action versions while their active rules and proof records agree.

    The caller supplies all edits since the last refresh. A missing edit feed
    requests a complete refresh. The index is derived and can start cold.
    """

    def __init__(self):
        self._members = {}
        self._versions = {}
        self._dependencies = {}
        self._actions_by_reference = {}

    def _set_dependencies(self, action, new):
        previous = self._dependencies.get(action, set())
        for ref in previous - new:
            consumers = self._actions_by_reference[ref]
            consumers.remove(action)
            if not consumers:
                del self._actions_by_reference[ref]
        for ref in new - previous:
            self._actions_by_reference.setdefault(ref, set()).add(action)
        if new:
            self._dependencies[action] = new
        else:
            self._dependencies.pop(action, None)

    def refresh(self, rules, read_proof, edits: EvidenceEdits | None = None):
        groups = _groups(rules)
        work = _new_work(groups)
        dirty = {action for action, ids in groups.items() if self._members.get(action) != ids}
        if edits is None:
            dirty.update(groups)
        else:
            for ref in edits.references():
                dirty.update(self._actions_by_reference.get(ref, ()))
        updates = {}
        for action in sorted(dirty & groups.keys()):
            deps = set()
            version = _read_action(groups[action], rules, read_proof, work, deps)
            updates[action] = (version, deps)
        for dropped in self._members.keys() - groups.keys():
            self._set_dependencies(dropped, set())
            self._versions.pop(dropped)
        for action, (version, deps) in updates.items():
            self._set_dependencies(action, deps)
            self._versions[action] = version
        self._members = groups
        return dict(self._versions), work
