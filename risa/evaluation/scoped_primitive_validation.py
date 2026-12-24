"""Versioned verification reuse over an immutable catalog of action rules."""

from dataclasses import replace
import json

from risa.engine.primitive_validation import (
    _observation_key, primitive_observation_pins, publish_validation_observation,
)


class ScopedPrimitiveValidation:
    """Reuse only certificates within the declared action scope and revision.

    The caller supplies disjoint scopes and a fixed learned rule catalog.
    Changes to the catalog require a new verifier. A disagreement or an
    incomplete panel leaves the covered action unavailable until reverified.
    """

    def __init__(self, state, catalog):
        self.state = state
        self.catalog = {scope: tuple(sorted(ids)) for scope, ids in catalog.items()}
        for scope, ids in self.catalog.items():
            if not ids or any(state.structural_primitives[key].input_conditions != {f"process:{scope}"}
                              for key in ids):
                raise ValueError("scope must name the only action on each of its rules")
        self.panels = {scope: {"revision": 0, "references": []} for scope in self.catalog}
        self.proofs = {}
        self.pending = set()

    def advance(self, scope, revision):
        if type(revision) is not int or revision < 1:
            raise ValueError("scope revisions must be positive integers")
        if revision <= self.panels[scope]["revision"]:
            return False
        self.panels[scope] = {"revision": revision, "references": []}
        self._withdraw(scope)
        return True

    def _withdraw(self, scope):
        self.proofs.pop(scope, None)
        self.pending.add(scope)

    def observe(self, scope, revision, source, observation_id, case):
        if case.action != scope:
            raise ValueError("observation is outside its declared scope")
        self.advance(scope, revision)
        panel = self.panels[scope]
        if revision < panel["revision"]:
            return False
        record_id = json.dumps([scope, revision, observation_id], separators=(",", ":"))
        publish_validation_observation(self.state, source, record_id, revision, case)
        reference = [source, record_id, revision]
        if reference in panel["references"]:
            return False
        panel["references"].append(reference)
        self._withdraw(scope)
        return True

    def refresh(self, *, full=False):
        """Recheck notified or newly evidenced scopes, or the entire catalog."""
        if not self.pending:
            return 0, 0
        scopes = sorted(self.catalog if full else self.pending)
        checks = 0
        for scope in scopes:
            refs = self.panels[scope]["references"]
            self.proofs.pop(scope, None)
            if len({source for source, _, _ in refs}) < 2:
                continue
            matches = []
            for rule_id in self.catalog[scope]:
                checks += 1
                pins = primitive_observation_pins(self.state, self.state.structural_primitives[rule_id], refs)
                if pins is not None:
                    matches.append({"rule": rule_id, "pins": pins})
            if len(matches) == 1:
                self.proofs[scope] = matches[0]
        self.pending.clear()
        return len(scopes), checks

    def active_rules(self):
        """Expose only current certificates and never mutate candidate rows."""
        observations = self.state.primitive_validation_observations
        rows = {}
        for scope, proof in self.proofs.items():
            revision = self.panels[scope]["revision"]
            refs = self.panels[scope]["references"]
            pins = {_observation_key(source, id_): version for source, id_, version in refs}
            row = self.state.structural_primitives[proof["rule"]]
            if (scope not in self.pending and pins and proof["pins"] == pins
                    and all(version == revision and observations.get(key, {}).get("revision") == version
                            for key, version in pins.items())
                    and row.evidence_event_ids <= self.state.events_by_id.keys()):
                rows[row.id] = replace(row, adopted=True)
        return rows

    def to_dict(self):
        return {"catalog": {scope: list(ids) for scope, ids in self.catalog.items()},
                "panels": self.panels, "proofs": self.proofs, "pending": sorted(self.pending)}

    @classmethod
    def from_dict(cls, state, payload):
        verifier = cls(state, payload["catalog"])
        verifier.panels = payload["panels"]
        verifier.proofs = payload["proofs"]
        verifier.pending = set(payload["pending"])
        if (verifier.panels.keys() != verifier.catalog.keys()
                or not verifier.pending <= verifier.catalog.keys()
                or any(proof["rule"] not in verifier.catalog.get(scope, ())
                       for scope, proof in verifier.proofs.items())):
            raise ValueError("inconsistent saved verification scopes")
        return verifier
