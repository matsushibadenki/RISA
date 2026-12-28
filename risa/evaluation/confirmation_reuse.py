"""Keep confirmation receipts bound to an input and its current rule evidence."""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class ConfirmationBinding:
    input_signature: str
    evidence_signature: str


class ScopedConfirmationCache:
    """A receipt is reusable only under the same input and evidence binding."""

    def __init__(self):
        self._entries = {}

    def __contains__(self, key):
        return key in self._entries

    def discard_changed(self, bindings):
        expired = [key for key, (binding, _) in self._entries.items() if bindings.get(key) != binding]
        for key in expired:
            del self._entries[key]
        return len(expired)

    def get(self, key, binding):
        entry = self._entries.get(key)
        return dict(entry[1]) if entry is not None and entry[0] == binding else None

    def remember(self, key, binding, receipt):
        self._entries[key] = (binding, dict(receipt))

    def to_dict(self):
        return {key: {"binding": asdict(binding), "receipt": dict(receipt)}
                for key, (binding, receipt) in self._entries.items()}

    @classmethod
    def from_dict(cls, snapshot):
        cache = cls()
        for key, entry in snapshot.items():
            cache.remember(key, ConfirmationBinding(**entry["binding"]), entry["receipt"])
        return cache


def answerable_confirmation_requests(pending, evaluate_plans):
    """Run one preflight per canonical source request using the caller's planner."""
    # Keep each request in its first position even when several probes share its plan.
    requests = {decision.source_request: item for item, decision in pending if decision.source_request is not None}
    outcomes, work = evaluate_plans(requests.values(), requests.keys())
    answerable = {request for request, row in zip(requests, outcomes, strict=True) if row["status"] == "plan"}
    return answerable, work
