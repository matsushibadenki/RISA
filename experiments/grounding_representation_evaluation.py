"""G3.4 representation and episode evidence audit with preregistered worlds."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, process_time
from unittest.mock import patch

from experiments.compositional_holdout import audit_split, heldout_cases, training_episode
from risa.core.state import RisaState
from risa.engine import composer
from risa.engine.graph_builder import normalize_label
from risa.engine.persistence import load_state, save_state
from risa.engine.primitive_grounding import _event_witness, build_primitive_grounding
from risa.engine.role_induction import effective_event_actor_roles, effective_event_target_roles
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name('g3_grounding_representation_manifest.json')


def panel(seed, rule):
    cases = heldout_cases(seed, rule)
    extras = []
    for case in cases:
        case['scope'] = 'episode'
        case['tags'] = ['audit', 'portable']
        if case['category'] == 'seen_path':
            renamed_actor = f"renamed:{case['actor']}"
            renamed = dict(case, id=f"renamed:{case['id']}", actor=renamed_actor,
                           target=renamed_actor if case['actor'] == case['target'] else f'device:{renamed_actor}',
                           tags=list(reversed(case['tags'])), equivalent=case['id'])
            extras.append(renamed)
            for ticket in ('a', 'b'):
                extras.append(dict(case, id=f"{case['id']}:ticket:{ticket}", category='ticket',
                                   start_action=f"finish_{case['finish']}", states=['ready', f'ticket_{ticket}'],
                                   expected=rule == 'independent' or ticket == case['finish']))
            if case['family'] == 'distinct':
                extras.append(dict(case, id=f"{case['id']}:rule", scope='rule', category='rule',
                                   actor=None, target=None, actor_roles=[], target_roles=[]))
    return cases + extras


def signature(case, projection):
    roles = lambda key: tuple(sorted({normalize_label(role) for role in case[key]}))
    return (
        case['start_action'], case['goal'], roles('actor_roles'),
        () if projection == 'drop_target_roles' else roles('target_roles'),
        None if projection == 'drop_identity' or case['target'] is None else case['actor'] == case['target'],
        None if projection == 'drop_energy' else case['energy'],
        tuple(sorted(s for s in case['states'] if projection != 'drop_ticket' or not s.startswith('ticket_'))),
        roles('tags'),
    )


def collision_audit(cases, projections):
    rows = {}
    for projection in projections:
        buckets = defaultdict(list)
        for case in cases:
            buckets[signature(case, projection)].append(case)
        conflicts = [bucket for bucket in buckets.values() if len({case['expected'] for case in bucket}) > 1]
        rows[projection] = dict(buckets=len(buckets), conflicts=len(conflicts),
            cases_in_conflicts=sum(map(len, conflicts)),
            categories=dict(Counter(case['category'] for b in conflicts for case in b)))
    return rows


def compose(state, case, indexed=False):
    return composer.compose_to_effect(state, case['start_action'], case['goal'],
        actor=case['actor'], target=case['target'], actor_roles=case['actor_roles'],
        target_roles=case['target_roles'], context_tags=case['tags'],
        start_states=case['states'], start_variables={'energy': case['energy']},
        max_steps=3, enable_candidate_concepts=False, use_grounding_index=indexed)


def grounding_proof(state, result, case, evidence_ids):
    proof = {}
    for pid in result.primitive_ids:
        ids = evidence_ids[pid]
        proof[pid] = tuple((eid, _event_witness(state.events_by_id[eid])) for eid in ids
                           if case['scope'] == 'rule' or matches(state.events_by_id[eid], case))
    return proof


def matches(event, case):
    actor_roles, target_roles, equal = _event_witness(event)
    return (bool(set(case['actor_roles']).intersection(actor_roles))
            and (not target_roles or bool(set(case['target_roles']).intersection(target_roles)))
            and (equal is None or equal == (case['actor'] == case['target'])))


def support_ids(state):
    return {pid: tuple(sorted(p.evidence_event_ids))
            for pid, p in state.structural_primitives.items()}


def capped_supports(state, case, supports, donors, policy):
    """Use the fixed donor or select one joint witness using the query."""
    if policy == 'donor':
        return donors
    selected = {}
    for pid, ids in supports.items():
        witness = next((eid for eid in ids if matches(state.events_by_id[eid], case)), None)
        selected[pid] = (witness,) if witness is not None else donors[pid]
    return selected


def donor_supports(supports, seed):
    return {pid: (min(ids, key=lambda eid: sha256(f'{seed}:{eid}'.encode()).digest()),) if ids else ()
            for pid, ids in supports.items()}


def run_capped(state, case, ids):
    def projected_events(state, primitive, diagnostics):
        return (state.events_by_id[eid] for eid in ids.get(primitive.id, ()))

    with patch.object(composer, '_grounding_events', projected_events):
        result = compose(state, case)
    return result, grounding_proof(state, result, case, ids)


def timed(metrics, stage, operation):
    cpu, wall = process_time(), perf_counter()
    value = operation()
    metrics[stage] = dict(cpu=process_time() - cpu, wall=perf_counter() - wall)
    return value


def eager_actor_binding_matches(state, primitive, actor_roles, actor, target, target_roles, diagnostics=None, indexed=False):
    """Require a joint typed evidence witness for actor/target binding.

    Identity equality is scoped to evidence carrying an explicit/induced actor
    role, matching the typed sequence contract; untyped abstract use remains.
    """
    if actor is None and not actor_roles and target is None and not target_roles:
        return True
    events = list(composer._grounding_events(state, primitive, diagnostics))
    typed = [(event, effective_event_actor_roles(event)) for event in events]
    if not any(roles for _, roles in typed):
        return True
    query_roles = {normalize_label(r) for r in actor_roles}
    for event, roles in typed:
        if not roles or not (query_roles & {normalize_label(r) for r in roles}):
            continue
        event_target_roles = {normalize_label(r) for r in effective_event_target_roles(event)}
        if (target is not None or target_roles) and event_target_roles and not event_target_roles.intersection(normalize_label(r) for r in target_roles):
            continue
        if actor is not None and target is not None and event.target is not None:
            if (normalize_label(actor) == normalize_label(target)) != (normalize_label(event.actor) == normalize_label(event.target)):
                continue
        return True
    return False


def lifecycle(events, cases, path, policy, repeats, seed):
    matcher = eager_actor_binding_matches if policy == 'eager' else composer._primitive_actor_binding_matches
    with patch.object(composer, '_primitive_actor_binding_matches', matcher):
        return _lifecycle(events, cases, path, policy, repeats, seed)


def _lifecycle(events, cases, path, policy, repeats, seed):
    metrics = {}
    state = RisaState()
    timed(metrics, 'train', lambda: train_events(state, events,
          TrainingOptions(enable_metabolism=False, enable_replay=False)))
    indexed = policy == 'indexed'
    if indexed:
        timed(metrics, 'build', lambda: build_primitive_grounding(state, measure_payload=False))
    supports = timed(metrics, 'proof_supports', lambda: support_ids(state))
    donors = timed(metrics, 'donor_prep', lambda: donor_supports(supports, seed)) if policy in ('matched', 'donor') else {}

    def query_batch(state):
        outputs = []
        for _ in range(repeats):
            for case in cases:
                if policy in ('matched', 'donor'):
                    ids = capped_supports(state, case, supports, donors, policy)
                    outputs.append(run_capped(state, case, ids))
                else:
                    result = compose(state, case, indexed)
                    outputs.append((result, grounding_proof(state, result, case, supports)))
        return outputs

    before = timed(metrics, 'query', lambda: query_batch(state))
    timed(metrics, 'save', lambda: save_state(state, path))
    restored = timed(metrics, 'restore', lambda: load_state(path))
    if indexed:
        timed(metrics, 'rebuild', lambda: build_primitive_grounding(restored, measure_payload=False))
    after = timed(metrics, 'query_after_restore', lambda: query_batch(restored))
    original = (path / 'state.json').read_bytes()
    timed(metrics, 'resave', lambda: save_state(restored, path))
    assert original == (path / 'state.json').read_bytes() == (path / 'state.json.bak').read_bytes()
    assert before == after and state.to_dict() == restored.to_dict()
    metrics['total'] = {clock: sum(stage[clock] for stage in metrics.values()) for clock in ('cpu', 'wall')}
    return metrics, before, original


def evaluate():
    manifest = json.loads(MANIFEST.read_text())
    assert manifest['max_steps'] == 3 and manifest['per_primitive_evidence_cap'] == 1
    rows = []
    for spec in manifest['worlds']:
        seed, rule = spec['seed'], spec['rule']
        events = [e for i in range(spec['episodes']) for e in training_episode(seed, rule, i)]
        cases = panel(seed, rule)
        audit_split(events, cases)
        collisions = collision_audit(cases, manifest['projections'])
        assert collisions['joint']['conflicts'] == 0
        timings, scores, native_differences = [], {}, {}
        parity_checks = 0
        baseline = None
        with TemporaryDirectory() as directory:
            for i in range(manifest['timing_pairs']):
                timings.append({})
                policies = ('eager', 'scan', 'indexed', 'matched', 'donor')
                for policy in policies if i % 2 == 0 else reversed(policies):
                    path = Path(directory) / f'{i}-{policy}'
                    timing, outputs, saved = lifecycle(events, cases, path, policy, manifest['query_repeats'], seed)
                    timings[-1][policy] = timing
                    if policy in ('eager', 'scan', 'indexed'):
                        if baseline is None:
                            baseline = outputs, saved
                        assert (outputs, saved) == baseline
                        parity_checks += len(outputs)
                    assert saved == baseline[1]
                    differences = dict(
                        results=sum(current[0] != native[0] for current, native in zip(outputs, baseline[0])),
                        evidence=sum(current[1] != native[1] for current, native in zip(outputs, baseline[0])),
                    )
                    assert native_differences.setdefault(policy, differences) == differences
                    by_id = dict(zip((case['id'] for case in cases), outputs))
                    counts = defaultdict(Counter)
                    for case, (result, proof) in zip(cases, outputs):
                        if 'equivalent' in case:
                            assert (result, proof) == by_id[case['equivalent']]
                        accepted = bool(result.primitive_ids)
                        for key in dict.fromkeys((case['scope'], case['category'])):
                            counts[key].update(cases=1, correct=int(accepted == case['expected']),
                                               false_accepts=int(accepted and not case['expected']))
                    if policy in scores:
                        assert scores[policy] == counts
                    scores[policy] = dict(counts)
        rows.append(dict(spec=spec, case_count=len(cases), collision_audit=collisions, scores=scores,
                         timings=timings, native_parity_checks=parity_checks, native_differences=native_differences,
                         restore_checks=len(cases) * manifest['query_repeats'] * len(policies) * manifest['timing_pairs'],
                         snapshot_sha256=sha256(baseline[1]).hexdigest()))
        print(f'Completed {seed}/{rule}', flush=True)
    return dict(manifest_sha256=sha256(MANIFEST.read_bytes()).hexdigest(), rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(), indent=2, sort_keys=True) + '\n')
