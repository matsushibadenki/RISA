"""Reconstructible joint-witness summaries for ordinary Primitive grounding.

The default mode invalidates on ingestion/learning. Explicitly build with
incremental=True to maintain appended support without full reconstruction.
Replacement ingestion invalidates; missing/new primitive references rebuild.
Call invalidate_primitive_grounding after direct Event/evidence corrections.
After invalidation/load, explicitly select incremental mode again if desired.
The JSON payload size measures a serializable summary, not Python heap usage.
Use grounding_payload_bytes for current size after incremental updates or
when a build defers size measurement with measure_payload=False.
Rows and target unions are private mutable sets: append does not copy or sort
existing witnesses. Canonical sorting occurs only during explicit export-size
measurement. Joint actor/target/identity rows remain indivisible.
An actor/target role lookup stores equality masks from individual witnesses;
queries inspect supplied role combinations instead of scanning stored rows.
Optional lookup_budget_bytes caps extra dictionary containers PER primitive;
overflow falls back to exact linear rows. This is not a total-memory/RSS cap.
total_lookup_budget_bytes additionally caps their sum across all primitives.
Global-budget builds allocate in sorted primitive/row order, while append keeps
existing allocations; freed space is available to new/rebuilt entries.
Budgets and allocation policy survive invalidation on the same state; reselect
after load. Opt-in allocation_policy='frequency' counts actor-binding accesses.
Call rebalance_primitive_grounding at a query-window boundary to promote by
recent accesses per dictionary byte; the default remains ID-order allocation.
"""
from collections import Counter
import json
import sys
from time import perf_counter, process_time

from risa.engine.graph_builder import normalize_label
from risa.engine.role_induction import effective_event_actor_roles, effective_event_target_roles


def invalidate_primitive_grounding(state):
    state._primitive_grounding_index = None


def _add_lookup(lookup, row):
    """Expand roles within ONE witness; equality masks never join evidence rows."""
    actor_roles, target_roles, equal = row
    mask = 3 if equal is None else (2 if equal else 1)
    for role in actor_roles:
        bucket = lookup.get(role)
        if bucket is None:
            bucket = lookup[role] = dict(any=0, wildcard=0, targets={})
        bucket['any'] |= mask
        if not target_roles:
            bucket['wildcard'] |= mask
        for target_role in target_roles:
            bucket['targets'][target_role] = bucket['targets'].get(target_role, 0) | mask


def _extend_lookup(lookup, row, size, budget):
    """Bound extra dictionary containers per primitive, not source rows or RSS.

    Discard on overflow; transient overshoot is limited to one actor bucket or target-dict growth.
    Once discarded, remain linear until an explicit rebuild or frequency rebalance.
    """
    if lookup is None:
        return None, 0
    if budget is None:
        _add_lookup(lookup, row)
        return lookup, 0
    if size > budget:
        return None, 0
    ars, trs, equal = row
    mask = 3 if equal is None else (2 if equal else 1)
    for ar in ars:
        bucket = lookup.get(ar)
        if bucket is None:
            before = sys.getsizeof(lookup)
            bucket = lookup[ar] = dict(any=0, wildcard=0, targets={})
            size += sys.getsizeof(lookup) - before + sys.getsizeof(bucket) + sys.getsizeof(bucket['targets'])
            if size > budget:
                return None, 0
        bucket['any'] |= mask
        if not trs:
            bucket['wildcard'] |= mask
        for tr in trs:
            targets = bucket['targets']
            before = sys.getsizeof(targets)
            targets[tr] = targets.get(tr, 0) | mask
            size += sys.getsizeof(targets) - before
            if size > budget:
                return None, 0
    return lookup, size


def _lookup_limit(per_primitive, total, used):
    remaining = None if total is None else max(0, total - used)
    if per_primitive is None:
        return remaining
    return per_primitive if remaining is None else min(per_primitive, remaining)


def _reusable_lookup(entry, rows, limit):
    if entry is None or entry['lookup'] is None:
        return False
    if limit is not None and not 0 < entry['lookup_bytes'] <= limit:
        return False
    return rows == entry['rows']


def _event_witness(event):
    actor_roles = tuple(sorted({normalize_label(r) for r in effective_event_actor_roles(event)}))
    target_roles = tuple(sorted({normalize_label(r) for r in effective_event_target_roles(event)}))
    equal = None if event.target is None else normalize_label(event.actor) == normalize_label(event.target)
    return actor_roles, target_roles, equal


def _witness_row_bytes(row):
    # Charge tuple and role storage even when shared with the normal index.
    # Event ID keys and the identity singleton are owned outside these rows.
    ar, tr, _ = row
    return (sys.getsizeof(row) + sys.getsizeof(ar) + sys.getsizeof(tr)
            + sum(map(sys.getsizeof, ar)) + sum(map(sys.getsizeof, tr)))


def _patch_witnesses(events, support_ids, old_entry, touched_ids, missing, bounded):
    """Stage changed Event rows and remove a joint row only when its count is zero."""
    counts = old_entry['witness_counts'].copy()
    by_event = old_entry['witness_by_event']
    patches = {}
    reads = 0
    canonical = {row: row for row in counts} if bounded else None
    changed_rows = set()
    for event_id in touched_ids:
        previous = by_event.get(event_id)
        if previous is not None:
            changed_rows.add(previous)
            counts[previous] -= 1
            if not counts[previous]:
                del counts[previous]
        row = None
        if event_id in support_ids:
            event = events.get(event_id)
            if event is None:
                missing.add(event_id)
            else:
                row = _event_witness(event)
                if canonical is not None:
                    row = canonical.setdefault(row, row)
                changed_rows.add(row)
                counts[row] += 1
                reads += 1
        patches[event_id] = row
    row_bytes = None
    if bounded:
        previous_counts = old_entry['witness_counts']
        row_bytes = old_entry['witness_row_bytes']
        for row in changed_rows:
            size = _witness_row_bytes(row)
            if row in previous_counts:
                row_bytes -= size + sys.getsizeof(previous_counts[row])
            if row in counts:
                row_bytes += size + sys.getsizeof(counts[row])
    return counts, by_event, patches, reads, row_bytes


def _retain_witness_caches(entries, pending, budget):
    used = 0
    for key, counts, by_event, patches, row_bytes in pending:
        for event_id, row in patches.items():
            if row is None:
                by_event.pop(event_id, None)
            else:
                by_event[event_id] = row
        size = 0
        if budget is not None:
            if row_bytes is None:
                row_bytes = sum(_witness_row_bytes(row) + sys.getsizeof(count)
                                for row, count in counts.items())
            size = sys.getsizeof(by_event) + sys.getsizeof(counts) + row_bytes
            if used + size > budget:
                continue
        entries[key].update(witness_counts=counts, witness_by_event=by_event,
                            witness_cache_bytes=size, witness_row_bytes=row_bytes)
        used += size
    return used


def _prepare_witness_cache(events, support_ids, rows, budget):
    """Prepare a count cache without rebuilding the existing query lookup."""
    counts = Counter()
    by_event = {}
    role_bytes = sum(_witness_row_bytes(row) for row in rows)
    minimum_row_bytes = role_bytes + len(rows) * sys.getsizeof(1)
    if sys.getsizeof(counts) + sys.getsizeof(by_event) + minimum_row_bytes > budget:
        return None, 0
    canonical = {row: row for row in rows}
    reads = 0
    for event_id in support_ids:
        event = events.get(event_id)
        if event is None:
            continue
        reads += 1
        row = canonical.get(_event_witness(event))
        if row is None:
            raise ValueError('refresh grounding before preparing witness counts')
        counts[row] += 1
        by_event[event_id] = row
        if reads % 64 == 0 and sys.getsizeof(counts) + sys.getsizeof(by_event) + minimum_row_bytes > budget:
            return None, reads
    row_bytes = role_bytes + sum(map(sys.getsizeof, counts.values()))
    if counts.keys() != rows:
        raise ValueError('refresh grounding before preparing witness counts')
    size = sys.getsizeof(counts) + sys.getsizeof(by_event) + row_bytes
    if size > budget:
        return None, reads
    return dict(witness_counts=counts, witness_by_event=by_event,
                witness_cache_bytes=size, witness_row_bytes=row_bytes), reads


def _estimate_witness_cache_bytes(support_ids, rows):
    """Size hint for planning only. Admission still measures actual bytes."""
    counts = Counter(dict.fromkeys(rows, 1))
    return (sys.getsizeof(dict.fromkeys(support_ids)) + sys.getsizeof(counts)
            + sum(_witness_row_bytes(row) + sys.getsizeof(1) for row in rows))


def build_primitive_grounding(state, *, incremental=False, lookup_budget_bytes=None,
                              total_lookup_budget_bytes=None, allocation_policy='id',
                              measure_payload=True, witness_count_min_supports=None,
                              witness_cache_budget_bytes=None, _witness_edits=None,
                              _witness_order=(), _lookup_entries=None, profile_cpu=False):
    if allocation_policy not in ('id', 'frequency'):
        raise ValueError('allocation_policy must be id or frequency')
    if allocation_policy == 'frequency' and total_lookup_budget_bytes is None:
        raise ValueError('frequency policy requires an explicit total lookup budget')
    if lookup_budget_bytes is not None and (type(lookup_budget_bytes) is not int or lookup_budget_bytes < 0):
        raise ValueError('lookup_budget_bytes must be a nonnegative integer or None')
    if total_lookup_budget_bytes is not None and (type(total_lookup_budget_bytes) is not int or total_lookup_budget_bytes < 0):
        raise ValueError('total_lookup_budget_bytes must be a nonnegative integer or None')
    if witness_count_min_supports is not None and (
        type(witness_count_min_supports) is not int or witness_count_min_supports < 1
    ):
        raise ValueError('witness_count_min_supports must be a positive integer or None')
    if witness_cache_budget_bytes is not None and (
        type(witness_cache_budget_bytes) is not int or witness_cache_budget_bytes < 0
    ):
        raise ValueError('witness_cache_budget_bytes must be a nonnegative integer or None')
    state._primitive_grounding_allocation_policy = allocation_policy
    state._primitive_grounding_total_lookup_budget = total_lookup_budget_bytes
    state._primitive_grounding_lookup_budget = lookup_budget_bytes
    started = perf_counter()
    entries, references, reads = {}, {}, 0
    missing = set()
    pending_witness_patches = []
    streaming_witnesses = witness_cache_budget_bytes is not None and not _witness_edits and not _witness_order
    witness_bytes_used = 0
    used = 0
    reused_lookups = 0
    support_cpu = lookup_cpu = 0.0
    primitives = state.structural_primitives.items()
    if total_lookup_budget_bytes is not None or witness_cache_budget_bytes is not None:
        primitives = sorted(primitives)
    for key, primitive in primitives:
        start_support = process_time() if profile_cpu else 0
        support_ids = primitive.evidence_event_ids
        candidate_budget = (witness_cache_budget_bytes - witness_bytes_used
                            if streaming_witnesses else witness_cache_budget_bytes)
        keep_counts = (witness_count_min_supports is not None
                       and len(support_ids) >= witness_count_min_supports
                       and candidate_budget != 0)
        patches = {}
        row_bytes = None
        if keep_counts and _witness_edits and key in _witness_edits:
            old_entry, touched_ids = _witness_edits[key]
            counts, by_event, patches, touched_reads, row_bytes = _patch_witnesses(
                state.events_by_id, support_ids, old_entry, touched_ids, missing,
                witness_cache_budget_bytes is not None)
            reads += touched_reads
            rows = set(counts)
        else:
            rows = set()
            counts = Counter() if keep_counts else None
            by_event = {} if keep_counts else None
            canonical = {} if keep_counts else None
            lower_row_bytes = 0
            for event_id in support_ids:
                event = state.events_by_id.get(event_id)
                if event is None:
                    missing.add(event_id)
                    continue
                reads += 1
                row = _event_witness(event)
                if keep_counts:
                    canonical_row = canonical.get(row)
                    if canonical_row is None:
                        canonical[row] = row
                        if streaming_witnesses:
                            lower_row_bytes += _witness_row_bytes(row) + sys.getsizeof(1)
                    else:
                        row = canonical_row
                    counts[row] += 1
                    by_event[event_id] = row
                    if streaming_witnesses and (
                        lower_row_bytes > candidate_budget
                        or (len(by_event) % 64 == 0 and
                            sys.getsizeof(counts) + sys.getsizeof(by_event) + lower_row_bytes
                            > candidate_budget)
                    ):
                        keep_counts = False
                        counts = by_event = canonical = None
                rows.add(row)
        if profile_cpu:
            start_lookup = process_time()
            support_cpu += start_lookup - start_support
        limit = _lookup_limit(lookup_budget_bytes, total_lookup_budget_bytes, used)
        prior = _lookup_entries.get(key) if _lookup_entries is not None else None
        if _reusable_lookup(prior, rows, limit):
            targets, lookup = prior['targets'], prior['lookup']
            lookup_bytes = 0 if limit is None else prior['lookup_bytes']
            reused_lookups += 1
        else:
            targets = {role for _, target_roles, _ in rows for role in target_roles}
            lookup = {}
            lookup_bytes = sys.getsizeof(lookup) if limit is not None else 0
            ordered_rows = sorted(rows, key=repr) if total_lookup_budget_bytes is not None else rows
            for row in ordered_rows:
                lookup, lookup_bytes = _extend_lookup(lookup, row, lookup_bytes, limit)
            if limit is not None and lookup_bytes > limit:
                lookup, lookup_bytes = None, 0
        if profile_cpu:
            start_metadata = process_time()
            lookup_cpu += start_metadata - start_lookup
        used += lookup_bytes
        entries[key] = dict(rows=rows, targets=targets, lookup=lookup, lookup_bytes=lookup_bytes,
                            actor_typed=any(ar for ar, _, _ in rows))
        if keep_counts:
            if streaming_witnesses:
                row_bytes = lower_row_bytes + sum(sys.getsizeof(n) - sys.getsizeof(1)
                                                  for n in counts.values())
                witness_bytes_used += _retain_witness_caches(
                    entries, [(key, counts, by_event, patches, row_bytes)], candidate_budget)
            else:
                pending_witness_patches.append((key, counts, by_event, patches, row_bytes))
        if profile_cpu:
            support_cpu += process_time() - start_metadata
        if allocation_policy == 'frequency':
            entries[key].update(query_hits=0, lookup_cost=None)
        references[key] = primitive
    index = dict(entries=entries, references=references, build_event_reads=reads,
                 signature_count=sum(len(e['rows']) for e in entries.values()),
                 payload_bytes=None)
    if measure_payload:
        index['payload_bytes'] = grounding_payload_bytes(index)
    index.update(allocation_policy=allocation_policy, rebalances=0, promotions=0, demotions=0,
                 total_lookup_budget_bytes=total_lookup_budget_bytes, lookup_bytes_used=used,
                 lookup_budget_bytes=lookup_budget_bytes, incremental=incremental, missing_event_ids=missing,
                 support_counts={key: len(p.evidence_event_ids) for key, p in references.items()},
                 update_event_reads=0, update_support_visits=0)
    if _witness_order:
        rank = {key: position for position, key in enumerate(_witness_order)}
        pending_witness_patches.sort(key=lambda item: (rank.get(item[0], len(rank)), item[0]))
    start_admission = process_time() if profile_cpu else 0
    index['witness_cache_bytes_used'] = witness_bytes_used + _retain_witness_caches(
        entries, pending_witness_patches, witness_cache_budget_bytes)
    index['lookup_reuses'] = reused_lookups
    if profile_cpu:
        support_cpu += process_time() - start_admission
        index['build_cpu_profile'] = dict(support=support_cpu, lookup=lookup_cpu)
    index['build_seconds'] = perf_counter() - started
    state._primitive_grounding_index = index
    return index


def prepare_grounding_ingest(state, event):
    index = getattr(state, '_primitive_grounding_index', None)
    if index is None:
        return
    if (not index['incremental'] or event.id in state.events_by_id
            or event.id in index['missing_event_ids']):
        invalidate_primitive_grounding(state)


def update_primitive_grounding(state, primitive, event_id, already_supported):
    """Maintain only appended support; corrections still require invalidation."""
    index = getattr(state, '_primitive_grounding_index', None)
    if index is None or not index['incremental']:
        return
    key = primitive.id
    current = index['entries'].get(key)
    old_count = len(current['rows']) if current else 0
    old_bytes = current['lookup_bytes'] if current else 0
    limit = _lookup_limit(index['lookup_budget_bytes'], index['total_lookup_budget_bytes'],
                          index['lookup_bytes_used'] - old_bytes)
    expected = len(primitive.evidence_event_ids) - (not already_supported)
    if (current is None or index['references'].get(key) is not primitive
            or index['support_counts'].get(key) != expected):
        ids = primitive.evidence_event_ids
        rows, targets, lookup = set(), set(), {}
        lookup_bytes = sys.getsizeof(lookup) if limit is not None else 0
    elif already_supported:
        return
    else:
        ids = (event_id,)
        rows, targets, lookup = current['rows'], current['targets'], current['lookup']
        lookup_bytes = current['lookup_bytes']
    actor_typed = bool(current and rows is current['rows'] and current['actor_typed'])
    for eid in ids:
        index['update_support_visits'] += 1
        event = state.events_by_id.get(eid)
        if event is None:
            index['missing_event_ids'].add(eid)
            continue
        index['update_event_reads'] += 1
        row = _event_witness(event)
        ar, tr, _ = row
        if row not in rows:
            rows.add(row)
            lookup, lookup_bytes = _extend_lookup(lookup, row, lookup_bytes, limit)
        actor_typed = actor_typed or bool(ar)
        targets.update(tr)
    if limit is not None and lookup_bytes > limit:
        lookup, lookup_bytes = None, 0
    index['lookup_bytes_used'] += lookup_bytes - old_bytes
    if current:
        index['witness_cache_bytes_used'] -= current.get('witness_cache_bytes', 0)
    index['signature_count'] += len(rows) - old_count
    index['entries'][key] = dict(rows=rows, targets=targets, lookup=lookup, lookup_bytes=lookup_bytes,
                                  actor_typed=actor_typed)
    if index['allocation_policy'] == 'frequency':
        index['entries'][key].update(query_hits=current.get('query_hits', 0) if current and index['references'].get(key) is primitive else 0, lookup_cost=None)
        # Repeated support for an identical joint row changes neither matcher
        # work nor dictionary shape. Keep only its transient measurements.
        if current and rows is current['rows'] and len(rows) == old_count:
            for field in ('lookup_cost', 'benefit_seconds', 'benefit_setup_cpu',
                          'calibration_key', 'calibration_report', 'calibration_reuses'):
                if field in current:
                    index['entries'][key][field] = current[field]
    index['references'][key] = primitive
    index['support_counts'][key] = len(primitive.evidence_event_ids)
    # Export-size accounting is deferred to explicit measurement, not queries.
    index['payload_bytes'] = None
    index.update(proposal=None, proposal_windows=0)


def rebalance_primitive_grounding(state, *, confirmation_windows=1, minimum_residency_windows=0,
                                   probe_cold_candidates=False, allocation_metric='frequency'):
    """Explicit query-window boundary. Rank recent actor-binding hits per byte.

    Optional confirmation requires the same proposed allocation in consecutive
    nonempty windows. Minimum residency holds the allocation for N boundaries
    after a move (the initial allocation starts at boundary zero). Empty windows
    break confirmation and do not advance residency. These are explicit caller
    controls, not latency/payback predictions; repeat them on each call.
    By default, unknown-cost linear candidates with no accesses this window are
    not probed or admitted. Their cost stays unknown so a later access can promote
    them. Retained lookups and known-cost candidates still participate normally.
    Set probe_cold_candidates=True to reproduce eager cost exploration.
    allocation_metric='benefit' requires explicit calibration using past samples.
    Rank positive predicted one-window net CPU savings per byte; uncalibrated
    entries remain linear. New rows/rebuild discard calibration; unchanged joint support preserves it. This is an
    estimate, not a guarantee; default ranking remains frequency.
    Counts reset after each window; no future queries or persisted state are used.
    Cost probes and promoted dictionaries are included in returned elapsed time.
    """
    if allocation_metric not in ('frequency', 'benefit'):
        raise ValueError('allocation_metric must be frequency or benefit')
    if type(probe_cold_candidates) is not bool:
        raise ValueError('probe_cold_candidates must be a bool')
    for name, value, lower in (('confirmation_windows', confirmation_windows, 1),
                               ('minimum_residency_windows', minimum_residency_windows, 0)):
        if type(value) is not int or value < lower:
            raise ValueError(f'{name} must be an integer >= {lower}')
    started = perf_counter()
    index = getattr(state, '_primitive_grounding_index', None)
    if index is None or index['allocation_policy'] != 'frequency':
        return dict(seconds=0., promotions=0, demotions=0, cost_probes=0)
    if (len(index['references']) != len(state.structural_primitives)
            or any(state.structural_primitives.get(k) is not v for k,v in index['references'].items())):
        # Structural changes invalidate both cost estimates and frequency history.
        build_primitive_grounding(state, incremental=index['incremental'],
            lookup_budget_bytes=index['lookup_budget_bytes'],
            total_lookup_budget_bytes=index['total_lookup_budget_bytes'], allocation_policy='frequency')
        return dict(seconds=perf_counter()-started, promotions=0, demotions=0, cost_probes=0)
    entries = index['entries']
    controls = (confirmation_windows, minimum_residency_windows, probe_cold_candidates, allocation_metric)
    if index.get('rebalance_controls') != controls:
        index.update(rebalance_controls=controls, proposal=None, proposal_windows=0,
                     query_window=0, last_move_window=0)
    if not any(e['query_hits'] for e in entries.values()):
        index.update(proposal=None, proposal_windows=0)
        return dict(seconds=perf_counter()-started, promotions=0, demotions=0, cost_probes=0)
    limit = _lookup_limit(index['lookup_budget_bytes'], index['total_lookup_budget_bytes'], 0)
    probes = 0
    def construct(entry):
        lookup, size = {}, sys.getsizeof({})
        for row in sorted(entry['rows'], key=repr):
            lookup, size = _extend_lookup(lookup, row, size, limit)
            if lookup is None:
                break
        return (None, 0) if size > limit else (lookup, size)
    for entry in entries.values():
        if allocation_metric == 'benefit' and entry.get('benefit_seconds', 0) <= 0:
            continue
        if entry['lookup_cost'] is None:
            if entry['lookup'] is not None:
                entry['lookup_cost'] = entry['lookup_bytes']
            elif probe_cold_candidates or entry['query_hits']:
                lookup, size = construct(entry)
                entry['lookup_cost'] = size if lookup is not None else float('inf')
                del lookup
                probes += 1
    eligible = (k for k,e in entries.items() if e['lookup_cost'] is not None)
    def value(entry):
        if allocation_metric == 'frequency':
            return entry['query_hits']
        saving = entry['query_hits'] * entry.get('benefit_seconds', 0)
        # One future window with the observed access count must cover both
        # calibration and the prospective reconstruction. No future lookahead.
        return saving - (entry.get('benefit_setup_cpu', float('inf'))
                         if entry['lookup'] is None else 0)
    if allocation_metric == 'benefit':
        eligible = (k for k in eligible if value(entries[k]) > 0)
    ranked = sorted(eligible, key=lambda k: (-value(entries[k]) / entries[k]['lookup_cost'], k))
    selected, used = set(), 0
    for key in ranked:
        size = entries[key]['lookup_cost']
        if size + used <= index['total_lookup_budget_bytes']:
            selected.add(key)
            used += size
    index['query_window'] += 1
    proposal = frozenset(selected)
    index['proposal_windows'] = index['proposal_windows'] + 1 if index['proposal'] == proposal else 1
    index['proposal'] = proposal
    current = {k for k,e in entries.items() if e['lookup'] is not None}
    if (index['proposal_windows'] < confirmation_windows
            or index['query_window'] - index['last_move_window'] < minimum_residency_windows):
        selected = current
    if selected != current:
        index['last_move_window'] = index['query_window']
    promotions = demotions = 0
    for key, entry in entries.items():
        if key not in selected and entry['lookup'] is not None:
            entry['lookup'], entry['lookup_bytes'] = None, 0
            demotions += 1
    for key in sorted(selected):
        entry = entries[key]
        if entry['lookup'] is None:
            entry['lookup'], entry['lookup_bytes'] = construct(entry)
            promotions += 1
    for entry in entries.values():
        entry['query_hits'] = 0
    index['lookup_bytes_used'] = sum(e['lookup_bytes'] for e in entries.values())
    index['rebalances'] += 1
    index['promotions'] += promotions
    index['demotions'] += demotions
    return dict(seconds=perf_counter()-started, promotions=promotions, demotions=demotions, cost_probes=probes)


def grounding_payload_bytes(index):
    payload = {key: dict(rows=sorted(entry['rows'], key=repr), targets=sorted(entry['targets']))
               for key, entry in index['entries'].items()}
    return len(json.dumps(payload, sort_keys=True).encode())


def grounding_entry(state, primitive, diagnostics=None):
    index = getattr(state, '_primitive_grounding_index', None)
    if (index is None or len(index['references']) != len(state.structural_primitives)
            or index['references'].get(primitive.id) is not primitive):
        index = build_primitive_grounding(state, incremental=bool(index and index['incremental']),
            lookup_budget_bytes=getattr(state, '_primitive_grounding_lookup_budget', None),
            total_lookup_budget_bytes=getattr(state, '_primitive_grounding_total_lookup_budget', None),
            allocation_policy=getattr(state, '_primitive_grounding_allocation_policy', 'id'))
        if diagnostics is not None:
            diagnostics['index_build_event_reads'] += index['build_event_reads']
    return index['entries'][primitive.id]


def actor_matches(entry, actor_roles, actor, target, target_roles, diagnostics=None):
    if actor is None and not actor_roles and target is None and not target_roles:
        return True
    if not entry['actor_typed']:
        return True
    if 'query_hits' in entry:
        entry['query_hits'] += 1
    ars, trs = {normalize_label(r) for r in actor_roles}, {normalize_label(r) for r in target_roles}
    if entry['lookup'] is None:
        for ar, tr, equal in entry['rows']:
            if diagnostics is not None:
                diagnostics['grounding_signature_checks'] += 1
            if not ars.intersection(ar):
                continue
            if (target is not None or target_roles) and tr and not trs.intersection(tr):
                continue
            if actor is not None and target is not None and equal is not None:
                if (normalize_label(actor) == normalize_label(target)) != equal:
                    continue
            return True
        return False
    required = 3
    if actor is not None and target is not None:
        required = 2 if normalize_label(actor) == normalize_label(target) else 1
    constrained_target = target is not None or bool(target_roles)
    for role in ars:
        bucket = entry['lookup'].get(role)
        if diagnostics is not None:
            diagnostics['grounding_lookup_probes'] = diagnostics.get('grounding_lookup_probes', 0) + 1
        if bucket is None:
            continue
        if not constrained_target:
            if bucket['any'] & required:
                return True
            continue
        if bucket['wildcard'] & required:
            return True
        for target_role in trs:
            if diagnostics is not None:
                diagnostics['grounding_lookup_probes'] = diagnostics.get('grounding_lookup_probes', 0) + 1
            if bucket['targets'].get(target_role, 0) & required:
                return True
    return False


def target_matches(entry, target_roles, diagnostics=None):
    if diagnostics is not None:
        diagnostics['grounding_signature_checks'] += 1
    return not entry['targets'] or bool(entry['targets'].intersection(normalize_label(r) for r in target_roles))
