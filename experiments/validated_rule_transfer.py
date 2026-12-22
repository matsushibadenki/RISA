"""Experiment-scoped transfer of independently verified, typed transition rules."""

from dataclasses import replace
import json

from experiments.factorized_table import factorized_planner_view
from risa.core.models import TransitionApplication
from risa.core.state import RisaState
from risa.engine.primitive_validation import PrimitiveValidationCase, verify_primitive_transition


def archive_verified_rules(donor):
    """Retain the selected rules and their witnesses, without donor readouts."""
    rows = {key: row for key, row in donor.structural_primitives.items()
            if row.adopted and row.validation_observation_revisions}
    event_ids = {event_id for row in rows.values() for event_id in row.evidence_event_ids}
    pattern_ids = {pattern_id for row in rows.values() for pattern_id in row.member_pattern_ids}
    pins = {key for row in rows.values() for key in row.validation_observation_revisions}
    return RisaState(
        patterns={key: donor.patterns[key] for key in pattern_ids},
        structural_primitives=rows,
        events_by_id={key: donor.events_by_id[key] for key in event_ids},
        primitive_validation_observations={key: donor.primitive_validation_observations[key] for key in pins},
        state_variable_specs=donor.state_variable_specs,
        exclusive_state_groups=donor.exclusive_state_groups,
    )


class ValidatedRuleTransfer:
    """Keep donor witnesses separate from the receiving learner and its graph."""

    def __init__(self, donor: RisaState, labels: dict[str, str]):
        if len(labels) != len(set(labels.values())):
            raise ValueError("ambiguous transfer labels")
        self.donor = donor
        self.labels = dict(labels)
        self.projected = {}
        self.admissions = {}
        self.checks = 0
        rows = donor.structural_primitives
        for rule_id, row in sorted(rows.items()):
            if row.adopted and row.validation_observation_revisions:
                if row.context_tags or row.superseded_by or len(row.input_conditions) != 1:
                    raise ValueError("only standalone, context-free transitions are supported")
                if any(
                    donor.primitive_validation_observations.get(key, {}).get("revision") != revision
                    for key, revision in row.validation_observation_revisions.items()
                ) or not row.evidence_event_ids <= donor.events_by_id.keys():
                    raise ValueError("donor evidence is missing or stale")
                self.projected[rule_id] = self._project(row)
        if not self.projected:
            raise ValueError("no independently validated donor rules")
        self.specs = {labels[name]: spec for name, spec in donor.state_variable_specs.items()}
        self.groups = {
            labels[group]: self._conditions(members) for group, members in donor.exclusive_state_groups.items()
        }
        self.witnesses = {
            event_id: donor.events_by_id[event_id]
            for row in self.projected.values() for event_id in sorted(row.evidence_event_ids)
        }

    def _conditions(self, values):
        return {f"{prefix}:{self.labels[name]}" for prefix, name in (value.split(":", 1) for value in values)}

    def _project(self, rule):
        return replace(
            rule,
            id=f"transferred:{rule.id}",
            input_conditions=self._conditions(rule.input_conditions),
            input_state_conditions=self._conditions(rule.input_state_conditions),
            learned_state_conditions=self._conditions(rule.learned_state_conditions),
            consumed_states=self._conditions(rule.consumed_states),
            state_group_updates={self.labels[group]: self.labels[name]
                                 for group, name in rule.state_group_updates.items()},
            numeric_preconditions={self.labels[name]: value for name, value in rule.numeric_preconditions.items()},
            state_variable_deltas={self.labels[name]: value for name, value in rule.state_variable_deltas.items()},
            output_state=self.labels[rule.output_state],
            output_states={self.labels[name] for name in rule.output_states},
            member_pattern_ids=set(),
            evidence_event_ids=set(rule.evidence_event_ids),
            # The donor pins stay in the archive and recipient pins in admissions.
            validation_observation_revisions={},
        )

    def _view(self, target, rows):
        if self.witnesses.keys() & target.events_by_id.keys():
            raise ValueError("donor and recipient Event IDs collide")
        for name in self.specs.keys() & target.state_variable_specs.keys():
            if self.specs[name] != target.state_variable_specs[name]:
                raise ValueError("incompatible state variable specification")
        view = factorized_planner_view(target, rows)
        view.events_by_id = target.events_by_id | self.witnesses
        view.state_variable_specs = self.specs | target.state_variable_specs
        view.exclusive_state_groups = target.exclusive_state_groups | {
            group: members | target.exclusive_state_groups.get(group, set())
            for group, members in self.groups.items()
        }
        return view

    def admit(self, target, source_rule_id, observation_keys, *, correct_variable=None):
        """Stage a rule against a revision-pinned independent confirmation panel.

        Only an integer lower bound can be changed. It must have an intact
        positive case at the bound and an otherwise identical rejected case
        immediately below it. Failure leaves admissions untouched. An old
        admission stops being visible as soon as one of its pins is stale.
        """
        view = self._view(target, {})
        rule = self.projected[source_rule_id]
        cases = []
        pins = {}
        witness_sources = {event.source for event in view.events_by_id.values()}
        seen_entities = {entity for event in view.events_by_id.values()
                         for entity in (event.actor, event.target)}
        for key in dict.fromkeys(observation_keys):
            record = target.primitive_validation_observations.get(key)
            if record is None or json.loads(key)[0] in witness_sources:
                return False
            case = dict(record["case"])
            if case["actor"] in seen_entities or case["target"] in seen_entities:
                return False
            if case["expected"] is not None:
                case["expected"] = TransitionApplication(**case["expected"])
            cases.append(PrimitiveValidationCase(**case))
            pins[key] = record["revision"]
        positive = [case for case in cases if case.expected is not None]
        negative = [case for case in cases if case.expected is None]
        if not positive or not negative or any(
            f"process:{case.action}" not in rule.input_conditions for case in cases
        ):
            return False

        override = {}
        if correct_variable is not None:
            if correct_variable not in rule.numeric_preconditions:
                return False
            bounds = set()
            for passed in positive:
                for failed in negative:
                    value = dict(passed.variables).get(correct_variable)
                    if (value is not None and float(value).is_integer()
                            and dict(failed.variables).get(correct_variable) == value - 1
                            and self._probe_inputs(passed, correct_variable)
                            == self._probe_inputs(failed, correct_variable)):
                        bounds.add(float(value))
            if len(bounds) != 1:
                return False
            override[correct_variable] = bounds.pop()
            rule = replace(rule, numeric_preconditions=rule.numeric_preconditions | override)

        for case in cases:
            self.checks += 1
            if not verify_primitive_transition(view, rule, case):
                return False
        self.admissions[source_rule_id] = {"minimum": override, "pins": pins}
        return True

    @staticmethod
    def _probe_inputs(case, variable):
        return (case.actor_roles, case.target_roles, case.actor == case.target,
                case.states, case.action, case.context_tags,
                tuple((key, value) for key, value in case.variables if key != variable))

    def planner_view(self, target):
        rows = dict(target.structural_primitives)
        for source_id, record in self.admissions.items():
            if not self._pins_match(target, record):
                continue
            rule = self.projected[source_id]
            rows[rule.id] = replace(rule, numeric_preconditions=rule.numeric_preconditions | record["minimum"])
        return self._view(target, rows)

    def proof(self, target, planner, rule_id):
        if not rule_id.startswith("transferred:"):
            return dict(events={event_id: target.events_by_id[event_id].to_dict()
                                for event_id in sorted(planner.structural_primitives[rule_id].evidence_event_ids)},
                        pins=planner.structural_primitives[rule_id].validation_observation_revisions)
        source_id = rule_id.removeprefix("transferred:")
        row = self.donor.structural_primitives[source_id]
        pins = self.admissions[source_id]["pins"]
        return dict(donor_rule=row.to_dict(),
                    donor_patterns={key: self.donor.patterns[key].to_dict()
                                    for key in sorted(row.member_pattern_ids)},
                    donor_events={event_id: self.donor.events_by_id[event_id].to_dict()
                                  for event_id in sorted(row.evidence_event_ids)},
                    donor_panel={key: self.donor.primitive_validation_observations[key]
                                 for key in row.validation_observation_revisions},
                    recipient_panel={key: target.primitive_validation_observations[key] for key in pins},
                    applied_rule=planner.structural_primitives[rule_id].to_dict(),
                    labels=self.labels)

    def to_dict(self):
        return {"donor": self.donor.to_dict(), "labels": self.labels, "admissions": self.admissions}

    @staticmethod
    def _pins_match(target, record):
        observations = target.primitive_validation_observations
        return bool(record["pins"]) and all(
            observations.get(key, {}).get("revision") == revision for key, revision in record["pins"].items()
        )

    @classmethod
    def from_dict(cls, payload, target):
        transfer = cls(RisaState.from_dict(payload["donor"]), payload["labels"])
        for source_id, record in payload["admissions"].items():
            if source_id not in transfer.projected or len(record["minimum"]) > 1 or not record["pins"]:
                raise ValueError("invalid saved admission")
            if transfer._pins_match(target, record):
                variable = next(iter(record["minimum"]), None)
                if (not transfer.admit(target, source_id, record["pins"], correct_variable=variable)
                        or transfer.admissions[source_id] != record):
                    raise ValueError("saved admission does not match the confirmation panel")
            else:
                transfer.admissions[source_id] = record
        return transfer
