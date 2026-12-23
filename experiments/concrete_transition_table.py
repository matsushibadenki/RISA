"""An exact-binding Event table for the shared composition planner."""

import json
from collections import defaultdict
from hashlib import sha256

from experiments.factorized_table import add_factorized_rows, factorized_planner_view
from risa.core.graph_store import GraphStore
from risa.core.state import RisaState
from risa.engine.learner import link_temporal_precedence


def binding(event):
    return event.actor, event.target


class ConcreteTransitionTable:
    """Keep one canonical transition row for each observed binding and contract."""

    def __init__(self):
        self.rows = defaultdict(dict)

    def append(self, state, events):
        batches = defaultdict(list)
        for event in events:
            batches[binding(event)].append(event)
        for scope, batch in batches.items():
            add_factorized_rows(self.rows[scope], batch)
        flat = {}
        for scope, rows in self.rows.items():
            for signature, row in rows.items():
                token = json.dumps([*scope, signature], separators=(",", ":"))
                row.id = f"concrete:{sha256(token.encode()).hexdigest()[:20]}"
                flat[row.id] = row
        result = factorized_planner_view(state, flat)
        result.enable_candidate_discovery = False
        return result


class ConcreteReadout:
    """Rebuild exact-binding row and precedence indexes from the saved witnesses."""

    def __init__(self, state):
        rows = defaultdict(dict)
        for key, row in state.structural_primitives.items():
            scope, = {binding(state.events_by_id[id_]) for id_ in row.evidence_event_ids}
            rows[scope][key] = row
        self.views = {}
        for scope, primitives in rows.items():
            view = factorized_planner_view(state, primitives)
            view.graph = GraphStore()
            self.views[scope] = view
        self.empty = RisaState()
        previous = {}
        for event in sorted(state.events_by_id.values(), key=lambda item: (item.timestamp, item.id)):
            scope = binding(event)
            episode = (scope, event.episode_id)
            link_temporal_precedence(self.views[scope], previous.get(episode), event)
            previous[episode] = event

    def __call__(self, query):
        return self.views.get((query["actor"], query["target"]), self.empty)
