"""Factorized Event contracts for the same-planner controls."""
from collections.abc import Iterable
from hashlib import sha256
import json

from risa.core.models import Event, StructuralPrimitive
from risa.core.state import RisaState


def add_factorized_rows(
    rows: dict[str, StructuralPrimitive], events: Iterable[Event], *, canonicalize: bool = True,
) -> None:
    for event in events:
        row = StructuralPrimitive(
            "", "transition", "joint",
            input_conditions={f"process:{event.action}"},
            input_state_conditions={f"state:{name}" for name in event.preconditions},
            consumed_states={f"state:{name}" for name in event.consumed_states},
            state_group_updates=event.state_group_updates,
            numeric_preconditions=event.numeric_preconditions,
            state_variable_deltas=event.state_variable_deltas,
            output_states=set(event.observed_effects), adopted=True, adoption_score=1,
        )
        signature = json.dumps(row.to_dict(), sort_keys=True)
        row.id = f"table:{sha256(signature.encode()).hexdigest()[:16]}"
        stored = rows.get(row.id)
        if stored is None:
            # Keep the historical row ID, but use the numeric representation
            # produced by loading a full table at the persistence boundary.
            if canonicalize:
                row.numeric_preconditions = {name: float(value) for name, value in row.numeric_preconditions.items()}
                row.state_variable_deltas = {name: float(value) for name, value in row.state_variable_deltas.items()}
            rows[row.id] = stored = row
        stored.evidence_event_ids.add(event.id)


def factorized_planner_view(state: RisaState, rows: dict[str, StructuralPrimitive]) -> RisaState:
    """Borrow current inputs for read-only composition and saving.

    The caller must finish querying and saving before advancing the learner
    or row index. A persisted snapshot reconstructs the usual read models.
    """
    return RisaState(
        graph=state.graph,
        events_by_id=state.events_by_id,
        state_variable_specs=state.state_variable_specs,
        exclusive_state_groups=state.exclusive_state_groups,
        structural_primitives=rows,
    )


class IncrementalFactorizedTable:
    """Maintain Event-backed rows when the learner changes.

    Supply every changed Event ID. The append path reuses all untouched
    rows. Reported replacement, removal, uncertain append counts or a new
    source map trigger a rebuild.
    """

    def __init__(self) -> None:
        self._source: dict[str, Event] | None = None
        self._seen: set[str] = set()
        self._rows: dict[str, StructuralPrimitive] = {}

    def refresh(self, state: RisaState, changed_event_ids: Iterable[str]) -> tuple[RisaState, int, bool]:
        """Return the planner view, processed Event count and rebuild flag."""
        source = state.events_by_id
        changed = dict.fromkeys(changed_event_ids)
        append = (
            source is self._source
            and not self._seen.intersection(changed)
            and len(source) == len(self._seen) + len(changed)
            and all(event_id in source for event_id in changed)
        )
        if append:
            # Build the changed rows before touching any existing support set.
            additions: dict[str, StructuralPrimitive] = {}
            add_factorized_rows(additions, (source[event_id] for event_id in changed))
            for row_id, row in additions.items():
                self._rows.setdefault(row_id, row).evidence_event_ids.update(row.evidence_event_ids)
            self._seen.update(changed)
            count = len(changed)
        else:
            rows: dict[str, StructuralPrimitive] = {}
            add_factorized_rows(rows, source.values())
            self._rows = rows
            self._seen = set(source)
            self._source = source
            count = len(source)
        return factorized_planner_view(state, self._rows), count, not append
