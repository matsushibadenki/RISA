"""Resolve versioned intermediate evidence at an exact episode location."""

from dataclasses import asdict, dataclass

from risa.core.models import Event
from risa.core.state import RisaState
from risa.engine.episode_observation import IntermediateObservation
from risa.engine.evidence import index_event_evidence, matching_evidence_event_ids


@dataclass(frozen=True)
class EvidenceLocation:
    episode: str
    actor: str
    target: str
    label: str
    position: int


@dataclass(frozen=True)
class EpisodeEvidenceRecord:
    id: str
    location: EvidenceLocation
    observation: IntermediateObservation

    def __post_init__(self):
        if self.observation.revision is None:
            raise ValueError("episode evidence needs a versioned observation")

    def to_dict(self):
        return dict(id=self.id, location=asdict(self.location), observation=self.observation.to_dict())


@dataclass(frozen=True)
class EvidenceLookup:
    status: str
    record: EpisodeEvidenceRecord | None
    reads: int
    candidates: int
    fallback: bool = False


class EpisodeEvidence:
    """Keep a stable record location across revisions and derive disposable indexes.

    The location comes from the request's dependency, and may name multiple
    sources. Ambiguous locations and incomplete or stale evidence withhold.
    The direct index never grants applicability, which is checked by the caller.
    """

    def __init__(self, records=(), *, direct=False):
        self._records = {}
        self._index = RisaState(enable_candidate_discovery=False)
        self._locations = {} if direct else None
        for record in records:
            self.submit(record)

    def submit(self, record):
        previous = self._records.get(record.id)
        if previous is not None:
            if record.observation.revision < previous.observation.revision or record == previous:
                return False
            if record.location != previous.location or record.observation.revision == previous.observation.revision:
                raise ValueError(f"conflicting location or revision for {record.id}")
        else:
            location = record.location
            index_event_evidence(self._index, Event(record.id, location.position, location.actor, location.label,
                                                   target=location.target, episode_id=location.episode))
            if self._locations is not None:
                self._locations.setdefault(location, []).append(record.id)
        self._records[record.id] = record
        return True

    def _candidates(self, location):
        return matching_evidence_event_ids(self._index, location.label, "__no_context__",
                                           actor=location.actor, target=location.target, exact_context=True)

    def _verify(self, ids, location, minimum_revision, budget, *, fallback=False):
        found = None
        reads = 0
        for key in ids:
            if reads == budget:
                return EvidenceLookup("budget", None, reads, len(ids), fallback)
            reads += 1
            record = self._records[key]
            if record.location != location:
                continue
            if found is not None:
                return EvidenceLookup("ambiguous", None, reads, len(ids), fallback)
            found = record
        if found is None:
            status = "missing"
        elif found.observation.revision < minimum_revision:
            status = "stale"
        elif not found.observation.complete:
            status = "incomplete"
        else:
            status = "ready"
        return EvidenceLookup(status, found, reads, len(ids), fallback)

    def lookup(self, location, *, minimum_revision, budget, near=None):
        if type(budget) is not int or budget < 0:
            raise ValueError("evidence read budget must be a nonnegative integer")
        if type(minimum_revision) is not int or minimum_revision < 0:
            raise ValueError("minimum revision must be a nonnegative integer")
        if self._locations is not None:
            ids = self._locations.get(location, ())
            direct = self._verify(ids, location, minimum_revision, budget)
            if direct.status not in {"missing", "stale"}:
                return direct
            # A known stale row was already read. Keep the remaining budget
            # for the exact fallback, and charge both passes to the caller.
            check = self._verify(self._candidates(location), location, minimum_revision,
                                 budget - direct.reads, fallback=True)
            return EvidenceLookup(check.status, check.record, direct.reads + check.reads,
                                  direct.candidates + check.candidates, True)
        ids = self._candidates(location)
        if near is not None:
            ids.sort(key=lambda key: abs(self._records[key].location.position - near))
        return self._verify(ids, location, minimum_revision, budget)

    def to_dict(self):
        return {key: self._records[key].to_dict() for key in sorted(self._records)}

    @classmethod
    def from_dict(cls, payload, *, direct=False):
        if any(key != row["id"] for key, row in payload.items()):
            raise ValueError("episode evidence key does not match its record ID")
        return cls((EpisodeEvidenceRecord(key, EvidenceLocation(**row["location"]),
                                          IntermediateObservation.from_dict(row["observation"]))
                    for key, row in payload.items()), direct=direct)
