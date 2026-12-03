from copy import deepcopy
import pytest
from experiments.grounding_frequency_evaluation import event, query, OPTIONS
from risa.core.state import RisaState
from risa.engine.runtime import train_events
from risa.engine import primitive_grounding as g
from risa.engine.grounding_corrections import GroundingCorrectionTracker


def world():
    state = RisaState()
    train_events(state, [event(p,k) for p in range(4) for k in range(12)], OPTIONS)
    g.build_primitive_grounding(state, incremental=True, total_lookup_budget_bytes=3000, allocation_policy='frequency')
    return state


def check(state):
    for p in range(4):
        for k in (0,1,11):
            for v in range(3):
                assert query(state,p,k,v,True) == query(state,p,k,v,False)
    assert state._primitive_grounding_index['lookup_bytes_used'] <= 3000


def test_local_correction_and_calibration_invalidation():
    state = world()
    tracker = GroundingCorrectionTracker(state)
    before = dict(tracker.index['entries'])
    for e in before.values(): e['calibration_key'] = 'old'
    state.events_by_id['0-0'].target = 'shared'
    report = tracker.refresh(['0-0'])
    assert report['mode'] == 'partial' and report['event_reads'] == 12
    touched = set(report['affected_primitives'])
    for k,e in tracker.index['entries'].items():
        assert (e is before[k]) == (k not in touched)
        assert ('calibration_key' in e) == (k not in touched)
    check(state)
    state.events_by_id['0-0'].target = 'other0'
    assert tracker.refresh(['0-0'])['mode'] == 'partial'
    check(state)
    assert tracker.refresh([])['mode'] == 'noop'


@pytest.mark.parametrize('change,reason', [
    ('unknown','unknown_dependencies'), ('new','untracked_event'),
    ('delete','event_deleted'), ('support','primitive_or_support_changed'),
    ('replace','primitive_or_support_changed'), ('new_primitive','primitive_set_changed'),
    ('wide','wide_fanout'), ('invalidate','index_replaced'), ('missing','missing_reference_changed')])
def test_fallbacks(change, reason):
    state = world()
    primitive = next(iter(state.structural_primitives.values()))
    if change == 'missing': primitive.evidence_event_ids.add('missing')
    if change == 'missing': g.build_primitive_grounding(state, total_lookup_budget_bytes=3000)
    tracker = GroundingCorrectionTracker(state)
    ids = ['0-0']
    if change == 'new': ids=['new']
    if change == 'delete': del state.events_by_id['0-0']
    if change == 'support':
        primitive.evidence_event_ids.remove(next(iter(primitive.evidence_event_ids)))
        primitive.evidence_event_ids.add('1-0')
    if change == 'replace': state.structural_primitives[primitive.id] = deepcopy(primitive)
    if change == 'new_primitive': del state.structural_primitives[primitive.id]
    if change == 'wide': ids=[f'{p}-0' for p in range(4)]
    if change == 'invalidate': g.invalidate_primitive_grounding(state)
    if change == 'missing':
        new=event(0,99);new.id='missing';state.events_by_id['missing']=new;ids=['missing']
    report = tracker.refresh(ids, dependencies_known=change!='unknown')
    assert report['mode']=='full' and report['reason']==reason
    check(state)


def test_shared_support_rebuilds_all_dependents_and_detects_append():
    state=world()
    ps=list(state.structural_primitives.values())
    ps[1].evidence_event_ids.add('0-0')
    g.build_primitive_grounding(state, incremental=True, total_lookup_budget_bytes=3000)
    tracker=GroundingCorrectionTracker(state,max_fraction=1)
    state.events_by_id['0-0'].actor_roles=['different','joint']
    state.events_by_id['0-0'].target_roles=['new','unit']
    assert tracker.refresh(['0-0'])['rebuilt_primitives']==2
    check(state)
    train_events(state,[event(0,12)],OPTIONS)
    assert tracker.refresh(['0-12'])['mode']=='full'
    check(state)


def test_constructor_refreshes_stale_cache_and_same_row_clears_calibration():
    state = world()
    state.events_by_id['0-0'].target = 'shared'
    tracker = GroundingCorrectionTracker(state)
    check(state)
    affected = tracker.reverse['0-0']
    for key in affected:
        tracker.index['entries'][key]['calibration_key'] = 'stale'
    tracker.refresh(['0-0'])
    assert all('calibration_key' not in tracker.index['entries'][k] for k in affected)
    check(state)


def test_storage_order_and_evidence_id_rename():
    state = world()
    tracker = GroundingCorrectionTracker(state)
    state.events_by_id = dict(reversed(list(state.events_by_id.items())))
    assert tracker.refresh([])['mode'] == 'noop'
    check(state)
    item = state.events_by_id.pop('0-0')
    item.id = 'renamed'
    state.events_by_id[item.id] = item
    for primitive in state.structural_primitives.values():
        if '0-0' in primitive.evidence_event_ids:
            primitive.evidence_event_ids.remove('0-0')
            primitive.evidence_event_ids.add('renamed')
    assert tracker.refresh(['0-0','renamed'])['reason'] == 'primitive_or_support_changed'
    check(state)


@pytest.mark.parametrize('fraction', [-1, 1.1, float('nan'), float('inf'), True, '0.5'])
def test_invalid_fraction(fraction):
    with pytest.raises(ValueError):
        GroundingCorrectionTracker(RisaState(), max_fraction=fraction)


def test_full_refresh_reuses_verified_dependencies_but_recaptures_modified_supports():
    state = world()
    tracker = GroundingCorrectionTracker(state)
    reverse = tracker.reverse
    for key in range(4):
        state.events_by_id[f'{key}-0'].target = 'shared'
    assert tracker.refresh([f'{p}-0' for p in range(4)])['reason'] == 'wide_fanout'
    assert tracker.reverse is reverse
    assert tracker.index is state._primitive_grounding_index
    assert tracker.index['payload_bytes'] is None
    check(state)
    restored = RisaState.from_dict(deepcopy(state.to_dict()))
    measured = g.build_primitive_grounding(restored, total_lookup_budget_bytes=3000)
    assert g.grounding_payload_bytes(tracker.index) == measured['payload_bytes']

    primitive = next(iter(state.structural_primitives.values()))
    primitive.evidence_event_ids.add('missing')
    assert tracker.refresh([])['reason'] == 'primitive_or_support_changed'
    assert tracker.reverse is not reverse
    assert primitive.id in tracker.reverse['missing']
    check(state)


def test_recorded_support_validation_detects_same_size_replacement():
    state = world()
    tracker = GroundingCorrectionTracker(state)
    primitive = next(p for p in state.structural_primitives.values()
                     if '0-0' in p.evidence_event_ids)
    state.events_by_id['0-0'].target = 'shared'
    report = tracker.refresh(['0-0'], changed_support_ids=[])
    assert report['mode'] == 'partial' and report['support_checks'] == 0
    before = query(state, 0, 0, 1, True)
    primitive.evidence_event_ids.remove('0-0')
    primitive.evidence_event_ids.add('1-0')
    report = tracker.refresh([], changed_support_ids=[primitive.id])
    assert report['reason'] == 'primitive_or_support_changed'
    assert report['support_checks'] == 12
    assert query(state, 0, 0, 1, True) != before
    check(state)


def test_recorded_support_validation_still_checks_structure():
    state = world()
    tracker = GroundingCorrectionTracker(state)
    key = next(iter(state.structural_primitives))
    state.structural_primitives[key] = deepcopy(state.structural_primitives[key])
    assert tracker.refresh([], changed_support_ids=[])['reason'] == 'primitive_or_support_changed'
    assert tracker.refresh([], changed_support_ids=['unknown'])['reason'] == 'untracked_primitive'
    check(state)


def test_incremental_supports_keep_shared_missing_links_until_last_removal():
    state = world()
    tracker = GroundingCorrectionTracker(state, max_fraction=0.75, incremental_supports=True)
    first, second = list(state.structural_primitives.values())[:2]
    missing = event(0, 99)
    for primitive in (first, second):
        primitive.evidence_event_ids.add(missing.id)
        report = tracker.refresh([], changed_support_ids=[primitive.id])
        assert report['mode'] == 'partial' and report['reverse_links_added'] == 1
    assert missing.id in tracker.index['missing_event_ids']
    state.events_by_id[missing.id] = missing
    report = tracker.refresh([missing.id], changed_support_ids=[])
    assert report['mode'] == 'partial' and report['rebuilt_primitives'] == 2
    assert missing.id not in tracker.index['missing_event_ids']
    check(state)

    del state.events_by_id[missing.id]
    assert tracker.refresh([missing.id], changed_support_ids=[])['mode'] == 'partial'
    first.evidence_event_ids.remove(missing.id)
    assert tracker.refresh([], changed_support_ids=[first.id])['reverse_links_removed'] == 1
    assert missing.id in tracker.index['missing_event_ids']
    second.evidence_event_ids.remove(missing.id)
    assert tracker.refresh([], changed_support_ids=[second.id])['reverse_links_removed'] == 1
    assert missing.id not in tracker.reverse
    assert missing.id not in tracker.index['missing_event_ids']
    check(state)


def test_incremental_supports_rebuild_on_wide_recorded_swap():
    state = world()
    tracker = GroundingCorrectionTracker(state, max_fraction=0.1, incremental_supports=True)
    key = next(k for k, p in state.structural_primitives.items() if '0-0' in p.evidence_event_ids)
    supports = state.structural_primitives[key].evidence_event_ids
    supports.remove('0-0')
    supports.add('1-0')
    report = tracker.refresh([], changed_support_ids=[key])
    assert report['reason'] == 'wide_fanout'
    assert key in tracker.reverse['1-0'] and '0-0' not in tracker.reverse
    check(state)


def test_incremental_supports_accept_new_event_and_link_in_one_refresh():
    state = world()
    tracker = GroundingCorrectionTracker(state, incremental_supports=True)
    primitive = next(p for p in state.structural_primitives.values()
                     if '0-0' in p.evidence_event_ids)
    added = event(0, 99)
    state.events_by_id[added.id] = added
    primitive.evidence_event_ids.add(added.id)
    report = tracker.refresh([added.id], changed_support_ids=[primitive.id])
    assert report['mode'] == 'partial' and report['reverse_links_added'] == 1
    assert list(tracker.reverse[added.id]) == [primitive.id]
    assert query(state, 0, 99, 0, True) == query(state, 0, 99, 0, False)
    check(state)


def test_link_record_replaces_one_witness_and_recovers_mismatch():
    state = world()
    tracker = GroundingCorrectionTracker(state, incremental_supports=True)
    primitive = next(p for p in state.structural_primitives.values()
                     if '0-0' in p.evidence_event_ids)
    supports = primitive.evidence_event_ids
    supports.remove('0-0')
    supports.add('1-0')
    report = tracker.refresh([], support_link_changes={primitive.id: (['1-0'], ['0-0'])})
    assert report['mode'] == 'partial'
    assert report['support_checks'] == 0 and report['link_checks'] == 2
    assert report['reverse_links_added'] == report['reverse_links_removed'] == 1
    assert '0-0' not in tracker.reverse and primitive.id in tracker.reverse['1-0']
    check(state)

    supports.remove('1-0')
    # The record claims an addition which is absent from the actual set.
    report = tracker.refresh([], support_link_changes={primitive.id: (['0-0'], ['1-0'])})
    assert report['reason'] == 'support_link_record_mismatch'
    assert primitive.id not in tracker.reverse['1-0']
    check(state)


def test_witness_counts_remove_only_last_support_and_restore_missing_event():
    state = world()
    tracker = GroundingCorrectionTracker(state, incremental_supports=True,
                                         witness_count_min_supports=1)
    key = next(k for k, p in state.structural_primitives.items() if '0-0' in p.evidence_event_ids)
    supports = state.structural_primitives[key].evidence_event_ids
    twin = deepcopy(state.events_by_id['0-0'])
    twin.id = 'twin'
    row = tracker.index['entries'][key]['witness_by_event']['0-0']

    supports.add(twin.id)
    tracker.refresh([], support_link_changes={key: ([twin.id], [])})
    assert twin.id in tracker.index['missing_event_ids']
    state.events_by_id[twin.id] = twin
    report = tracker.refresh([twin.id], support_link_changes={})
    assert report['witness_delta_entries'] == report['event_reads'] == 1
    assert tracker.index['entries'][key]['witness_counts'][row] == 2
    assert twin.id not in tracker.index['missing_event_ids']

    supports.remove('0-0')
    report = tracker.refresh([], support_link_changes={key: ([], ['0-0'])})
    assert report['event_reads'] == 0
    assert tracker.index['entries'][key]['witness_counts'][row] == 1
    check(state)

    del state.events_by_id[twin.id]
    tracker.refresh([twin.id], support_link_changes={})
    assert row not in tracker.index['entries'][key]['rows']
    assert twin.id in tracker.index['missing_event_ids']
    check(state)

    state.events_by_id[twin.id] = twin
    tracker.refresh([twin.id], support_link_changes={})
    assert tracker.index['entries'][key]['witness_counts'][row] == 1
    check(state)


def test_witness_cache_budget_and_delta_guard():
    from sys import getsizeof

    state = world()
    key = next(k for k, p in state.structural_primitives.items() if '0-0' in p.evidence_event_ids)
    primitive = state.structural_primitives[key]
    for k in range(80):
        item = deepcopy(state.events_by_id['0-0'])
        item.id = f'heavy-{k}'
        state.events_by_id[item.id] = item
        primitive.evidence_event_ids.add(item.id)
    options = dict(incremental_supports=True, witness_count_min_supports=64)
    tracker = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=10000)
    needed = tracker.index['witness_cache_bytes_used']
    assert 0 < needed < 10000
    zero = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=needed - 1)
    assert zero.index['witness_cache_bytes_used'] == 0
    legacy = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=needed)
    assert legacy.index['witness_cache_bytes_used'] == needed
    state.events_by_id['0-0'].target = 'shared'
    assert legacy.refresh(['0-0'], support_link_changes={})['reason'] == 'wide_fanout'

    tracker = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=10000,
                                         witness_delta_guard=True)
    state.events_by_id['0-0'].target = 'another'
    report = tracker.refresh(['0-0'], support_link_changes={})
    assert report['mode'] == 'partial' and report['event_reads'] == 1
    assert report['guard_work'] < report['support_work']
    assert tracker.index['witness_cache_bytes_used'] <= 10000
    entry = tracker.index['entries'][key]
    counts = entry['witness_counts']
    measured = getsizeof(entry['witness_by_event']) + getsizeof(counts)
    measured += sum(g._witness_row_bytes(row) + getsizeof(count) for row, count in counts.items())
    assert measured == tracker.index['witness_cache_bytes_used']
    check(state)


def test_witness_cache_growth_can_evict_count_metadata():
    state = world()
    options = dict(incremental_supports=True, witness_count_min_supports=12, max_fraction=1)
    initial = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=100000)
    budget = initial.index['witness_cache_bytes_used']
    tracker = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=budget)
    primitive = next(p for p in state.structural_primitives.values() if '0-0' in p.evidence_event_ids)
    item = event(0, 99)
    state.events_by_id[item.id] = item
    primitive.evidence_event_ids.add(item.id)
    report = tracker.refresh([item.id], support_link_changes={primitive.id: ([item.id], [])})
    assert report['witness_delta_entries'] == 1
    assert 'witness_counts' not in tracker.index['entries'][primitive.id]
    assert tracker.index['witness_cache_bytes_used'] <= budget
    assert query(state, 0, 99, 0, True) == query(state, 0, 99, 0, False)
    check(state)


def test_rebalance_witness_cache_moves_under_cap_and_survives_full_refresh():
    state = world()
    keys = [next(k for k, primitive in state.structural_primitives.items()
                 if f'{p}-0' in primitive.evidence_event_ids) for p in (0, 1)]
    options = dict(incremental_supports=True, witness_count_min_supports=12)
    initial = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=100000)
    cap = max(initial.index['entries'][k]['witness_cache_bytes'] for k in keys)
    tracker = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=cap)
    assert 'witness_counts' in tracker.index['entries'][keys[0]]
    before = tracker.index['entries'][keys[1]]['rows']
    report = tracker.rebalance_witness_caches({keys[1]: 4})
    # The fixture shares no rows initially, so no cache has an estimated saving.
    assert not report['promoted']
    for key, eid in zip(keys, ('0-0', '1-0')):
        item = deepcopy(state.events_by_id[eid])
        item.id += '-duplicate'
        state.events_by_id[item.id] = item
        state.structural_primitives[key].evidence_event_ids.add(item.id)
        tracker.refresh([item.id], support_link_changes={key: ([item.id], [])})
    assert tracker.index['entries'][keys[1]]['rows'] == before
    assert not tracker.rebalance_witness_caches({keys[1]: 1})['promoted']
    assert not tracker.rebalance_witness_caches(
        {keys[1]: 4}, expected_remaining_corrections={keys[1]: 1})['promoted']
    assert not tracker.rebalance_witness_caches(
        {keys[1]: 4}, expected_remaining_corrections={keys[0]: 80, keys[1]: 24})['promoted']
    first_window = tracker.rebalance_witness_caches_from_windows({}, {keys[1]: 24})
    assert first_window['forecast'] == {} and not first_window['promoted']
    report = tracker.rebalance_witness_caches_from_windows({keys[1]: 24}, {keys[1]: 25})
    assert report['forecast'] == {keys[1]: 24}
    assert report['promoted'] == [keys[1]] and report['demoted'] == [keys[0]]
    assert tracker.index['witness_cache_bytes_used'] <= cap
    tracker.refresh([], dependencies_known=False)
    assert 'witness_counts' in tracker.index['entries'][keys[1]]
    assert 'witness_counts' not in tracker.index['entries'][keys[0]]
    check(state)


def test_reverse_link_buckets_share_singletons_and_shrink_after_unsharing():
    state = world()
    tracker = GroundingCorrectionTracker(state, incremental_supports=True)
    first, other = list(state.structural_primitives.values())[:2]
    eid, peer = sorted(first.evidence_event_ids)[:2]
    assert tracker.reverse[eid] is tracker.reverse[peer]
    other.evidence_event_ids.add(eid)
    tracker.refresh([], support_link_changes={other.id: ([eid], [])})
    assert set(tracker.reverse[eid]) == {first.id, other.id}
    other.evidence_event_ids.remove(eid)
    tracker.refresh([], support_link_changes={other.id: ([], [eid])})
    assert tracker.reverse[eid] is tracker.reverse[peer]
    check(state)


def test_failed_witness_admission_is_reused_until_entry_changes():
    state = world()
    primitive = next(p for p in state.structural_primitives.values() if '0-0' in p.evidence_event_ids)
    twin = deepcopy(state.events_by_id['0-0'])
    twin.id = 'duplicate'
    state.events_by_id[twin.id] = twin
    primitive.evidence_event_ids.add(twin.id)
    tracker = GroundingCorrectionTracker(state, incremental_supports=True,
                                         witness_count_min_supports=12,
                                         witness_cache_budget_bytes=1)
    observations = {primitive.id: 8}
    assert tracker.rebalance_witness_caches(observations)['rejected'] == 1
    again = tracker.rebalance_witness_caches(observations)
    assert again['skipped_rejections'] == 1 and again['probes'] == 0
    state.events_by_id['0-1'].target = 'changed'
    tracker.refresh(['0-1'], support_link_changes={})
    assert tracker.rebalance_witness_caches(observations)['rejected'] == 1
    check(state)


def test_history_forecast_can_promote_two_competing_entries():
    state = world()
    keys = []
    for p in range(4):
        eid = f'{p}-0'
        key = next(k for k, primitive in state.structural_primitives.items()
                   if eid in primitive.evidence_event_ids)
        keys.append(key)
        for n in range(8):
            twin = deepcopy(state.events_by_id[eid])
            twin.id = f'{eid}-duplicate-{n}'
            state.events_by_id[twin.id] = twin
            state.structural_primitives[key].evidence_event_ids.add(twin.id)
    options = dict(incremental_supports=True, witness_count_min_supports=12)
    reference = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=100000)
    sizes = sorted(e['witness_cache_bytes'] for e in reference.index['entries'].values())
    cap = sum(sizes[-2:])
    assert cap < sum(sizes[:3])
    tracker = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=cap)
    assert all('witness_counts' in tracker.index['entries'][k] for k in keys[:2])
    previous = {keys[2]: 8, keys[3]: 7}
    latest = {keys[2]: 7, keys[3]: 8}
    report = tracker.rebalance_witness_caches_from_windows(previous, latest)
    assert report['promoted'] == sorted(keys[2:])
    assert report['demoted'] == sorted(keys[:2])
    assert tracker.index['witness_cache_bytes_used'] <= cap
    check(state)


def test_shift_forecast_drops_declining_share_and_dampens_new_hotspot():
    tracker = GroundingCorrectionTracker(world(), incremental_supports=True,
                                         witness_count_min_supports=12,
                                         witness_cache_budget_bytes=10000)
    old, new = list(tracker.index['entries'])[:2]
    report = tracker.rebalance_witness_caches_from_windows(
        {old: 10}, {old: 3, new: 8}, suppress_stale=True)
    assert report['shift_detected'] and report['forecast'] == {new: 4}
    stable = tracker.rebalance_witness_caches_from_windows(
        {old: 6, new: 4}, {old: 6, new: 4}, suppress_stale=True)
    assert not stable['shift_detected'] and stable['forecast'] == {old: 6, new: 4}
    check(tracker.state)


def test_joint_selection_can_replace_one_large_incumbent_with_two_promotions():
    state = world()
    keys = []
    for p, extra in enumerate((75, 75, 200, 70)):
        eid = f'{p}-0'
        primitive = next(pr for pr in state.structural_primitives.values()
                         if eid in pr.evidence_event_ids)
        keys.append(primitive.id)
        for n in range(extra):
            item = deepcopy(state.events_by_id[eid])
            item.id = f'{eid}-batch-{n}'
            state.events_by_id[item.id] = item
            primitive.evidence_event_ids.add(item.id)
    options = dict(incremental_supports=True, witness_count_min_supports=12)
    ref = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=100000)
    costs = {k: e['witness_cache_bytes'] for k, e in ref.index['entries'].items()}
    cap = max(costs[keys[2]], costs[keys[1]] + costs[keys[3]])
    assert cap < costs[keys[2]] + min(costs[k] for k in keys if k != keys[2])
    tracker = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=cap)
    warm = {keys[2]: 10}
    tracker.rebalance_witness_caches(warm, expected_remaining_corrections=warm)
    observations = {keys[1]: 10, keys[2]: 5, keys[3]: 10}
    ranked = tracker.rebalance_witness_caches(observations, expected_remaining_corrections=observations)
    assert not ranked['promoted']
    grouped = tracker.rebalance_witness_caches(
        observations, expected_remaining_corrections=observations, joint_selection=True)
    assert grouped['promoted'] == sorted([keys[1], keys[3]])
    assert grouped['demoted'] == [keys[2]]
    assert grouped['joint_plan']['estimated_promotion_reads'] == 169
    assert tracker.index['witness_cache_bytes_used'] <= cap
    check(state)


def test_return_guards_defer_then_release_under_a_single_cache_budget():
    state = world()
    keys = []
    for p in (0, 1):
        eid = f'{p}-0'
        primitive = next(pr for pr in state.structural_primitives.values()
                         if eid in pr.evidence_event_ids)
        keys.append(primitive.id)
        for n in range(12):
            item = deepcopy(state.events_by_id[eid])
            item.id = f'{eid}-grace-{n}'
            state.events_by_id[item.id] = item
            primitive.evidence_event_ids.add(item.id)
    options = dict(incremental_supports=True, witness_count_min_supports=13)
    reference = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=100000)
    cap = max(reference.index['entries'][k]['witness_cache_bytes'] for k in keys)
    home, away = ({key: 8} for key in keys)

    for policy in (dict(promotion_confirmation_windows=2), dict(incumbent_grace_windows=1)):
        tracker = GroundingCorrectionTracker(state, **options, witness_cache_budget_bytes=cap)

        def decide(counts):
            return tracker.rebalance_witness_caches(
                counts, expected_remaining_corrections=counts, joint_selection=True, **policy)

        decide(home)
        blocked = decide(away)
        assert not blocked['promoted']
        if 'promotion_confirmation_windows' in policy:
            assert blocked['deferred'] == keys[1:]
        else:
            assert blocked['protected'] == keys[:1]
        assert not decide(home)['promoted']
        assert not decide(away)['promoted']
        assert decide(away)['promoted'] == keys[1:]
        assert tracker.index['witness_cache_bytes_used'] <= cap
        check(state)


def test_shift_confidence_uses_only_resolved_previous_episodes():
    from types import SimpleNamespace

    from risa.engine.grounding_shift_history import CorrectionShiftHistory

    home, away = {'home': 8}, {'away': 8}
    index = {'entries': {'home': {}, 'away': {}}}
    tracker = SimpleNamespace(
        index=index,
        state=SimpleNamespace(_primitive_grounding_index=index),
        rebalance_witness_caches_from_windows=lambda *args, **kwargs: {'promoted': ['delegated']},
    )

    returns = CorrectionShiftHistory()
    for window in (home, home, away, home, away, home):
        returns.rebalance(tracker, window)
    result = returns.rebalance(tracker, away)
    assert result['resolved_shifts'] == 2 and result['persistence_rate'] == 0.25
    assert result['new_shift'] and result['withheld']
    assert not result['promoted']
    assert returns.rebalance(tracker, away)['outcome'] == 'persisted'

    holds = CorrectionShiftHistory()
    for window in (home, home, away, away, home, home):
        holds.rebalance(tracker, window)
    result = holds.rebalance(tracker, away)
    assert result['resolved_shifts'] == 2 and result['persistence_rate'] == 0.75
    assert result['new_shift'] and not result['withheld']
    assert result['promoted'] == ['delegated']
    assert holds.rebalance(tracker, home)['outcome'] == 'returned'


def test_recent_shift_history_evicts_old_outcomes_without_using_future_windows():
    from types import SimpleNamespace

    from risa.engine.grounding_shift_history import CorrectionShiftHistory

    home, away, other = {'home': 8}, {'away': 8}, {'other': 8}
    index = {'entries': {key: {} for key in ('home', 'away', 'other')}}
    tracker = SimpleNamespace(
        index=index,
        state=SimpleNamespace(_primitive_grounding_index=index),
        rebalance_witness_caches_from_windows=lambda *args, **kwargs: {'promoted': ['delegated']},
    )
    cumulative = CorrectionShiftHistory()
    recent = CorrectionShiftHistory(max_resolved_shifts=4)
    for counts in [home, home] + [away, away, home, home] * 4 + [away, home] * 3:
        cumulative.rebalance(tracker, counts)
        recent.rebalance(tracker, counts)
    cumulative_choice = cumulative.rebalance(tracker, away)
    recent_choice = recent.rebalance(tracker, away)
    assert cumulative_choice['resolved_shifts'] == 11
    assert not cumulative_choice['withheld']
    assert recent_choice['resolved_shifts'] == 4
    assert recent_choice['persistence_rate'] == pytest.approx(2 / 6)
    assert recent_choice['withheld']
    latest = recent.rebalance(tracker, other)
    assert latest['outcome'] == 'other' and latest['resolved_shifts'] == 4
    for invalid in (0, 1, True, 2.5):
        with pytest.raises(ValueError):
            CorrectionShiftHistory(max_resolved_shifts=invalid)


def test_matching_lookup_is_reused_only_while_rows_and_budget_allow_it():
    state = world()
    primitive = next(p for p in state.structural_primitives.values() if '0-0' in p.evidence_event_ids)
    duplicate = deepcopy(state.events_by_id['0-0'])
    duplicate.id = 'lookup-reuse-twin'
    state.events_by_id[duplicate.id] = duplicate
    primitive.evidence_event_ids.add(duplicate.id)
    tracker = GroundingCorrectionTracker(state, incremental_supports=True,
                                         witness_count_min_supports=1, profile_build_cpu=True)
    prior = tracker.index['entries'][primitive.id]['lookup']
    assert prior is not None
    primitive.evidence_event_ids.remove(duplicate.id)
    report = tracker.refresh([], support_link_changes={primitive.id: ([], [duplicate.id])})
    assert report['lookup_reuses'] == 1
    assert tracker.index['entries'][primitive.id]['lookup'] is prior
    assert report['build_cpu_profile'].keys() == {'support', 'lookup'}

    state.events_by_id['0-0'].target = state.events_by_id['0-0'].actor
    report = tracker.refresh(['0-0'], support_link_changes={})
    assert report['lookup_reuses'] == 0
    assert tracker.index['entries'][primitive.id]['lookup'] is not prior
    check(state)
