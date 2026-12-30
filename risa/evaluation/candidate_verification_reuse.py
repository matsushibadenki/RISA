"""Retain candidate verification within explicitly isolated planner scopes."""

from copy import copy, deepcopy
from hashlib import sha256
import json

from risa.engine.candidate_discovery import rebuild_candidate_inference_index


def _planner_view(state, candidates):
    view = copy(state)
    view.unnamed_concept_candidates = deepcopy(candidates)
    view.candidate_inference_index = {}
    rebuild_candidate_inference_index(view)
    return view


def verify_candidate_scope(state, verify):
    """Validate against a view isolated from the ongoing learner's candidate decisions."""
    view = _planner_view(state, state.unnamed_concept_candidates)
    return view, verify(view)


class CandidateVerificationReuse:
    """Keep one decision per scope for the exact read-only verification inputs.

    The state must contain the entire planner scope, including ordinary rules,
    graph and evidence. The caller supplies current revisions and a key binding
    the verification function, its policy and complete panels. This cache is
    runtime-only. Use a fresh cache after restoring or changing the verifier.
    """

    def __init__(self):
        self._verified = {}

    def verify(self, scope, state, revisions, evaluation_key, verify):
        if revisions is None or revisions.keys() != state.events_by_id.keys() or not evaluation_key:
            self._verified.pop(scope, None)
            view, result = verify_candidate_scope(state, verify)
            return view, result, False
        payload = {
            "state": state.to_dict(),
            "candidates": {key: row.to_dict() for key, row in state.unnamed_concept_candidates.items()},
            "revisions": revisions,
            "evaluation": evaluation_key,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        signature = sha256(raw).digest()
        retained = self._verified.get(scope)
        if retained is not None and retained[0] == signature:
            _, candidates, result = retained
            return _planner_view(state, candidates), deepcopy(result), True
        self._verified.pop(scope, None)
        view, result = verify_candidate_scope(state, verify)
        self._verified[scope] = signature, deepcopy(view.unnamed_concept_candidates), deepcopy(result)
        return view, result, False
