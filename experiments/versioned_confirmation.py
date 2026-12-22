"""Evaluate current confirmation pairs with version and provenance checks."""
from dataclasses import dataclass
from itertools import combinations

from experiments.permission_inference import MatchedAttempts
from experiments.prerequisite_confirmation import classify_confirmation
from risa.engine.graph_builder import normalize_label


@dataclass(frozen=True)
class ConfirmationPacket:
    key: str
    revision: int
    origin: str
    pair: MatchedAttempts
    minimum_revision: int = 0

    def __post_init__(self):
        if not self.key or not self.origin:
            raise ValueError("a confirmation needs an observation key and origin")
        if any(type(value) is not int or value < 0 for value in (self.revision, self.minimum_revision)):
            raise ValueError("confirmation revisions must be nonnegative integers")


@dataclass(frozen=True)
class ConfirmationDecision:
    status: str
    proof: tuple[ConfirmationPacket, ...] = ()


def independent(first, second):
    a, b = first.pair.success, second.pair.success
    a_entities = {normalize_label(entity) for entity in (a.actor, a.target) if entity}
    b_entities = {normalize_label(entity) for entity in (b.actor, b.target) if entity}
    return (first.origin != second.origin and a.episode_id != b.episode_id
            and not a_entities.intersection(b_entities))


class ConfirmationLedger:
    """Replace whole pairs at new revisions and withhold conflicted versions."""

    def __init__(self, offer, scope):
        self.offer = offer
        self.scope = scope
        self.latest = {}
        self.minimum = {}
        self.conflicted = set()

    def ingest(self, packet):
        key = packet.key
        self.minimum[key] = max(self.minimum.get(key, 0), packet.minimum_revision)
        previous = self.latest.get(key)
        if packet.revision < self.minimum[key] or (previous and packet.revision < previous.revision):
            return "stale"
        if previous and packet.revision == previous.revision:
            if packet.origin == previous.origin and packet.pair == previous.pair:
                return "duplicate"
            self.conflicted.add(key)
            return "conflict"
        self.latest[key] = packet
        self.conflicted.discard(key)
        return "current"

    def decide(self, required):
        if required not in (1, 2):
            raise ValueError("confirmation count must be one or two")
        votes = {"required": [], "irrelevant": []}
        for key, packet in self.latest.items():
            if key in self.conflicted or packet.revision < self.minimum[key]:
                continue
            result = classify_confirmation(self.offer, packet.pair, self.scope)
            if result in votes:
                if required == 1:
                    return ConfirmationDecision(result, (packet,))
                votes[result].append(packet)
        winners = []
        for value, packets in votes.items():
            proof = next((pair for pair in combinations(packets, 2) if independent(*pair)), ())
            if proof:
                winners.append(ConfirmationDecision(value, proof))
        if len(winners) == 1:
            return winners[0]
        return ConfirmationDecision("conflict" if all(votes.values()) else "insufficient")
