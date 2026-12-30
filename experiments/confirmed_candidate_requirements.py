"""Apply a version-bound contrast to a derived candidate-learning view."""

from dataclasses import asdict, dataclass, replace

from experiments.permission_inference import MatchedAttempts, labels, transition_scope
from experiments.prerequisite_confirmation import ConfirmationOffer
from experiments.versioned_confirmation import ConfirmationLedger, ConfirmationPacket
from risa.core.models import Event
from risa.core.state import event_from_record
from risa.engine.graph_builder import normalize_label


@dataclass(frozen=True)
class ConfirmedRequirement:
    reference: Event
    revision: int
    signal: str
    packets: tuple[ConfirmationPacket, ...]
    status: str

    @classmethod
    def assess(cls, reference, revision, signal, packets):
        signal = normalize_label(signal)
        ledger = ConfirmationLedger(ConfirmationOffer("disputed", signal, True, 1), transition_scope(reference))
        accepted = tuple(packet for packet in packets if packet.revision == revision
                         and packet.key.rpartition("/")[0] == reference.id
                         and packet.pair.success.source == packet.origin
                         and labels(packet.pair.success.observed_states_before) == labels(reference.observed_states_before) | {signal})
        for packet in accepted:
            ledger.ingest(packet)
        decision = ledger.decide(required=2)
        return cls(reference, revision, signal, accepted, decision.status)

    def project(self, event):
        # Keep the declared contract, effects, binding and resources within
        # the exact scope of the contrast. Never remove an explicit constraint.
        if (self.status not in {"required", "irrelevant"}
                or transition_scope(event) != transition_scope(self.reference)
                or labels(event.preconditions) != labels(self.reference.preconditions)):
            return event
        signal = self.signal
        if self.status == "irrelevant" and signal not in labels(event.preconditions) and signal in labels(event.observed_states_before):
            return replace(event, observed_states_before=[name for name in event.observed_states_before
                                                         if normalize_label(name) != signal])
        if self.status == "required" and signal not in labels(event.preconditions):
            return replace(event, preconditions=[*event.preconditions, signal])
        return event

    def withholds(self, query):
        reference = self.reference
        return (self.status not in {"required", "irrelevant"}
                and normalize_label(query["start_action"]) == normalize_label(reference.action)
                and labels(reference.preconditions) <= labels(query["start_states"])
                and labels(reference.actor_roles) == labels(query["actor_roles"])
                and labels(reference.target_roles) == labels(query["target_roles"])
                and (normalize_label(query["actor"]) == normalize_label(query["target"]))
                == (normalize_label(reference.actor) == normalize_label(reference.target))
                and self.signal not in labels(query["start_states"]))

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, row):
        reference = event_from_record(row["reference"]["id"], row["reference"])
        packets = []
        for packet in row["packets"]:
            pair = packet["pair"]
            decoded = MatchedAttempts(*(event_from_record(pair[name]["id"], pair[name]) for name in ("success", "blocked")),
                                      pair["success_variables"], pair["blocked_variables"])
            packets.append(ConfirmationPacket(**{**packet, "pair": decoded}))
        restored = cls.assess(reference, row["revision"], row["signal"], packets)
        if restored.status != row["status"]:
            raise ValueError("saved prerequisite decision differs from its versioned observations")
        return restored
