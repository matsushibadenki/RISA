"""Compare successive correction windows in disjoint compositional worlds."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tracemalloc

from experiments.compositional_grounding_costs import _query
from experiments.compositional_holdout import heldout_cases, training_episode
from experiments.grounding_frequency_evaluation import OPTIONS
from experiments.grounding_payback_evaluation import timed, content_digest
from risa.core.state import RisaState
from risa.engine.grounding_corrections import GroundingCorrectionTracker
from risa.engine.persistence import load_state, save_state
from risa.engine.primitive_grounding import build_primitive_grounding
from risa.engine.runtime import train_events

ARMS = ('scan', 'full', 'partial')
BUDGET = 4096


def build(state):
    return build_primitive_grounding(state, total_lookup_budget_bytes=BUDGET,
                                     allocation_policy='frequency', measure_payload=False)


def setup_tracker(state):
    state._primitive_grounding_total_lookup_budget = BUDGET
    state._primitive_grounding_allocation_policy = 'frequency'
    return GroundingCorrectionTracker(state)


def memory(state):
    copy = RisaState.from_dict(deepcopy(state.to_dict()))
    tracemalloc.start()
    try:
        tracker = setup_tracker(copy)
        retained, peak = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        keys = sorted(copy.events_by_id)[:1]
        copy.events_by_id[keys[0]].target = copy.events_by_id[keys[0]].actor
        tracker.refresh(keys)
        _, correction_peak = tracemalloc.get_traced_memory()
        return dict(setup_retained=retained, setup_peak=peak, local_peak=correction_peak)
    finally:
        tracemalloc.stop()


def run(seed):
    trajectories = []
    for world in ('independent', 'coupled'):
        base = RisaState()
        episodes = [training_episode(seed, world, i) for i in range(33)]
        train_events(base, [event for episode in episodes[:32] for event in episode], OPTIONS)
        snapshot = base.to_dict()
        panel = [(case, enabled) for case in heldout_cases(seed + 101, world)
                 for enabled in (False, True)]
        states = {arm: RisaState.from_dict(deepcopy(snapshot)) for arm in ARMS}
        tracker, partial_setup = timed(lambda: setup_tracker(states['partial']))
        _, full_setup = timed(lambda: build(states['full']))
        trajectory = dict(world=world, seed=seed, memory=memory(base),
                          setup=dict(partial=partial_setup, full=full_setup), windows=[])
        originals = sorted(base.events_by_id)
        for window, count in enumerate((1, 8, 32, 1, 8, 32, 1, 8, 32)):
            keys = (originals[window:window + 1] if window % 3 != 2 else originals[::4])
            append = window == 4
            if append:
                keys = [event.id for event in episodes[-1]]
            costs = {}
            expected = None
            order = (seed + window) % len(ARMS)
            cases = (panel[window:] + panel[:window])[:count]
            with TemporaryDirectory() as directory:
                for arm in ARMS[order:] + ARMS[:order]:
                    state = states[arm]
                    candidates = {key: item.to_dict()
                                  for key, item in state.unnamed_concept_candidates.items()}

                    def edit():
                        if append:
                            train_events(state, deepcopy(episodes[-1]), OPTIONS)
                            return
                        for key in keys:
                            item = state.events_by_id[key]
                            item.target = item.actor if item.target != item.actor else 'corrected-target'
                            item.target_roles = [*item.target_roles, 'corrected-role']

                    _, editing = timed(edit)
                    report = None
                    if arm == 'partial':
                        report, refresh = timed(lambda: tracker.refresh(keys))
                    elif arm == 'full':
                        _, refresh = timed(lambda: build(state))
                    else:
                        refresh = dict(cpu=0, wall=0)

                    def ask(query_state, batch):
                        return [_query(query_state, *case, arm != 'scan') for case in batch]

                    answers, queries = timed(lambda: ask(state, cases))
                    path = Path(directory) / arm
                    _, save = timed(lambda: save_state(state, path))
                    restored, load = timed(lambda: load_state(path))
                    saved = (path / 'state.json').read_bytes()
                    payload = state.to_dict()
                    assert restored.to_dict() == payload
                    complete = ask(state, panel)
                    assert ask(restored, panel) == complete
                    if expected is None:
                        expected = (answers, complete, payload, saved)
                    assert (answers, complete, payload, saved) == expected
                    after = {key: item.to_dict()
                             for key, item in state.unnamed_concept_candidates.items()}
                    costs[arm] = dict(edit=editing, refresh=refresh, query=queries,
                                      save=save, load=load, report=report,
                                      candidates_added=len(after.keys() - candidates.keys()),
                                      candidates_removed=len(candidates.keys() - after.keys()),
                                      candidates_modified=sum(after[k] != candidates[k]
                                                              for k in after.keys() & candidates.keys()))
            trajectory['windows'].append(dict(queries=count, append=append, edits=keys,
                                              comparisons=3 * len(panel), costs=costs,
                                              saved_digest=content_digest(saved)))
        trajectories.append(trajectory)
    return trajectories


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('seed', type=int)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(run(args.seed), indent=2) + '\n')
