"""Attribute persisted bytes in a native compact RISA snapshot."""

import json


_SECTIONS = {
    "events": "events",
    "graph": "graph",
    "structural_primitives": "rules",
    "derived_candidates": "candidates",
    "candidate_evaluations": "candidates",
    "structural_adaptation_candidates": "candidates",
    "primitive_validation_observations": "verification_observations",
    "event_primitive_ids": "persisted_indexes",
    "concept_members": "persisted_indexes",
    "compacted_role_readouts": "persisted_indexes",
}

_REFERENCE_SECTIONS = {"structural_primitives", "derived_candidates", "candidate_evaluations"}
_REFERENCE_FIELDS = {
    "evidence_event_ids",
    "supporting_event_ids",
    "counterexample_event_ids",
    "evaluation_event_ids",
    "development_evaluation_event_ids",
    "final_evaluation_event_ids",
    "validation_observation_revisions",
    "parent_candidate_ids",
    "parent_evidence_digests",
    "evidence_digest",
}


def _compact_size(value):
    return len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def compact_snapshot_breakdown(saved: bytes) -> dict[str, int]:
    """Partition the primary snapshot exactly once, with nested references separated.

    Field names and separators travel with their values. Outer object framing
    is separate. Restored-only indexes have no persisted bytes here.
    """
    snapshot = json.loads(saved)
    sections = dict.fromkeys((*_SECTIONS.values(), "evidence_references", "metadata", "framing"), 0)
    sections["framing"] = 2 + max(0, len(snapshot) - 1)
    for key, value in snapshot.items():
        field_bytes = _compact_size(key) + 1 + _compact_size(value)
        if key in _REFERENCE_SECTIONS:
            for record in value.values():
                remaining = {name: item for name, item in record.items() if name not in _REFERENCE_FIELDS}
                if len(remaining) < len(record):
                    reference_bytes = _compact_size(record) - _compact_size(remaining)
                    sections["evidence_references"] += reference_bytes
                    field_bytes -= reference_bytes
        sections[_SECTIONS.get(key, "metadata")] += field_bytes
    if sum(sections.values()) != len(saved):
        raise ValueError("storage accounting requires the native compact JSON format")
    return sections
