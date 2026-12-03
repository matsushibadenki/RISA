"""Explicit correction of a derived grounding cache, not learned-world repair.

Call after direct Event edits and before the next indexed query. All edited IDs
must be supplied; unreported in-place changes cannot be detected here. Unknown
rule/dependency changes require dependencies_known=False (full rebuild).
Nothing in this tracker is persisted or installed in normal ingestion.
"""
from itertools import combinations
from math import isfinite
from types import SimpleNamespace

from risa.engine.primitive_grounding import (
    _estimate_witness_cache_bytes,
    _prepare_witness_cache,
    build_primitive_grounding,
)


_WITNESS_FIELDS = ('witness_counts', 'witness_by_event', 'witness_cache_bytes', 'witness_row_bytes')
_MAX_BATCH_CANDIDATES = 8


def _correction_distribution_shifted(previous, latest):
    before, after = sum(previous.values()), sum(latest.values())
    if not before or not after:
        return False
    overlap = sum(min(previous.get(key, 0) * after, count * before)
                  for key, count in latest.items())
    return 3 * overlap < 2 * before * after


class GroundingCorrectionTracker:
    def __init__(self, state, *, max_fraction=0.5, incremental_supports=False,
                 witness_count_min_supports=None, witness_cache_budget_bytes=None,
                 witness_delta_guard=False, profile_build_cpu=False):
        if isinstance(max_fraction, bool) or not isinstance(max_fraction, (int, float)) or not isfinite(max_fraction) or not 0 <= max_fraction <= 1:
            raise ValueError('max_fraction must be finite and in [0, 1]')
        self.state = state
        self.max_fraction = max_fraction
        if type(incremental_supports) is not bool:
            raise ValueError('incremental_supports must be boolean')
        self.incremental_supports = incremental_supports
        if witness_count_min_supports is not None and not incremental_supports:
            raise ValueError('witness counts require incremental_supports')
        if type(witness_delta_guard) is not bool:
            raise ValueError('witness_delta_guard must be boolean')
        self.witness_count_min_supports = witness_count_min_supports
        self.witness_cache_budget_bytes = witness_cache_budget_bytes
        self.witness_delta_guard = witness_delta_guard
        self.profile_build_cpu = profile_build_cpu
        self._witness_order = ()
        self._promotion_controls = None
        # Establish a trusted baseline even if an older cache predates edits.
        # This initial full build is part of the tracker's measured setup cost.
        self._rebuild()
        self._capture()

    def _rebuild(self):
        state = self.state
        old = getattr(state, '_primitive_grounding_index', None)
        return build_primitive_grounding(state,
            incremental=bool(old and old['incremental']),
            lookup_budget_bytes=getattr(state, '_primitive_grounding_lookup_budget', None),
            total_lookup_budget_bytes=getattr(state, '_primitive_grounding_total_lookup_budget', None),
            allocation_policy=getattr(state, '_primitive_grounding_allocation_policy', 'id'),
            witness_count_min_supports=self.witness_count_min_supports,
            witness_cache_budget_bytes=self.witness_cache_budget_bytes,
            _witness_order=self._witness_order,
            _lookup_entries=old['entries'] if old is not None else None,
            profile_cpu=self.profile_build_cpu,
            measure_payload=False)

    def _capture(self):
        self.index = self.state._primitive_grounding_index
        self.references = dict(self.state.structural_primitives)
        self.supports = {k: set(p.evidence_event_ids) for k, p in self.references.items()}
        self.reverse = {}
        self._single_owner = {key: (key,) for key in self.supports}
        for key, ids in self.supports.items():
            for eid in ids:
                self._add_reverse_link(eid, key)

    def _add_reverse_link(self, eid, key):
        owners = self.reverse.get(eid)
        if owners is None:
            self.reverse[eid] = self._single_owner[key]
        elif isinstance(owners, tuple):
            self.reverse[eid] = [owners[0], key]
        else:
            owners.append(key)

    def rebalance_witness_caches_from_windows(self, previous_counts, latest_counts, *,
                                              suppress_stale=False, joint_selection=False,
                                              promotion_confirmation_windows=1,
                                              incumbent_grace_windows=0):
        """Use only two completed, comparable windows to estimate the next.

        Credit the smaller count observed in both windows. Callers should
        reset their history when the duration or collection policy changes.
        Optionally suppress declining candidates after a change in distribution.
        """
        if type(suppress_stale) is not bool:
            raise ValueError('suppress_stale must be boolean')
        if any(key not in self.index['entries'] or type(count) is not int or count < 0
               for counts in (previous_counts, latest_counts) for key, count in counts.items()):
            raise ValueError('correction counts must be nonnegative integers for known Primitives')
        forecast = {key: min(previous_counts[key], count)
                    for key, count in latest_counts.items() if key in previous_counts}
        shifted = suppress_stale and _correction_distribution_shifted(previous_counts, latest_counts)
        if shifted:
            before, after = sum(previous_counts.values()), sum(latest_counts.values())
            # A one-window burst can reverse. Use only half of the latest
            # count for candidates whose share held steady or grew.
            forecast = {key: count // 2 for key, count in latest_counts.items()
                        if count * before >= previous_counts.get(key, 0) * after}
        report = self.rebalance_witness_caches(
            latest_counts, expected_remaining_corrections=forecast,
            joint_selection=joint_selection,
            promotion_confirmation_windows=promotion_confirmation_windows,
            incumbent_grace_windows=incumbent_grace_windows)
        return dict(report, forecast=forecast, shift_detected=shifted)

    def rebalance_witness_caches(self, correction_counts, *, minimum_corrections=2,
                                 expected_remaining_corrections=None, joint_selection=False,
                                 promotion_confirmation_windows=1, incumbent_grace_windows=0):
        """Allocate a finite budget from observations of a completed window.

        Call after refreshing all edits. Counts map Primitive IDs to observed
        correction opportunities. Query lookups and authoritative state are
        independent of the resulting count-cache allocation.
        Require at least two observations per promoted entry by default.
        An optional forecast ranks expected avoided support reads minus the
        cost of reading a new cache, including the value of incumbent caches.
        Joint selection compares feasible combinations under a small-candidate
        limit, using byte estimates only for planning.
        Confirmation requires consecutive proposed windows. The grace period
        protects an incumbent after its observed correction count goes quiet.
        """
        budget = self.witness_cache_budget_bytes
        minimum = self.witness_count_min_supports
        if budget is None or minimum is None:
            raise ValueError('witness cache rebalancing requires counts and a finite budget')
        if type(minimum_corrections) is not int or minimum_corrections < 1:
            raise ValueError('minimum_corrections must be a positive integer')
        if type(promotion_confirmation_windows) is not int or promotion_confirmation_windows < 1:
            raise ValueError('promotion_confirmation_windows must be a positive integer')
        if type(incumbent_grace_windows) is not int or incumbent_grace_windows < 0:
            raise ValueError('incumbent_grace_windows must be a nonnegative integer')
        if type(joint_selection) is not bool:
            raise ValueError('joint_selection must be boolean')
        if joint_selection and expected_remaining_corrections is None:
            raise ValueError('joint selection requires a correction forecast')
        state = self.state
        if (getattr(state, '_primitive_grounding_index', None) is not self.index
                or state.structural_primitives.keys() != self.references.keys()
                or any(p is not self.references[k] for k, p in state.structural_primitives.items())):
            raise ValueError('refresh grounding before rebalancing witness caches')
        report = dict(probes=0, rejected=0, skipped_rejections=0,
                      event_reads=0, promoted=[], demoted=[], joint_plan=None,
                      deferred=[], protected=[])
        entries = self.index['entries']
        current = {key for key, entry in entries.items() if 'witness_counts' in entry}
        forecast = expected_remaining_corrections
        for counts in (correction_counts,) if forecast is None else (correction_counts, forecast):
            if any(key not in entries or type(count) is not int or count < 0
                   for key, count in counts.items()):
                raise ValueError('correction counts must be nonnegative integers for known Primitives')
        controls = (promotion_confirmation_windows, incumbent_grace_windows, minimum_corrections)
        guarded = promotion_confirmation_windows > 1 or incumbent_grace_windows > 0
        protected = set()
        if guarded:
            if controls != self._promotion_controls:
                self._proposal_streaks = {}
                self._incumbent_active = {}
            self._promotion_controls = controls
        else:
            if self._promotion_controls is not None:
                self._proposal_streaks.clear()
                self._incumbent_active.clear()
            self._promotion_controls = None
        if incumbent_grace_windows:
            self._incumbent_active = {
                key: age + 1
                for key, age in self._incumbent_active.items() if key in current
                and age < incumbent_grace_windows
            }
            for key in current:
                if correction_counts.get(key, 0) >= minimum_corrections:
                    self._incumbent_active[key] = 0
            protected = {key for key, age in self._incumbent_active.items()
                         if 0 < age <= incumbent_grace_windows}
            report['protected'] = sorted(protected)
        scores = {}
        keys = correction_counts.keys() if forecast is None else correction_counts.keys() | current
        for key in keys:
            count = correction_counts.get(key, 0)
            supports = len(self.supports[key])
            if supports < minimum or (count < minimum_corrections and
                                      (forecast is None or key not in current)):
                continue
            saving = supports - len(entries[key]['rows'])
            score = count * saving if forecast is None else forecast.get(key, 0) * saving
            if forecast is not None and key not in current:
                score -= supports
            if score > 0:
                scores[key] = score
        if not scores or budget == 0:
            if guarded:
                self._proposal_streaks = {}
            return report
        if protected:
            scores = {key: score for key, score in scores.items() if key not in protected}
        ordered = sorted(scores, key=lambda key: (
            -scores[key], forecast is not None and key not in current, key))
        protected_bytes = sum(entries[key]['witness_cache_bytes'] for key in protected)
        if joint_selection and ordered and (protected or len(ordered) > 1) and len(ordered) <= _MAX_BATCH_CANDIDATES:
            report['joint_plan'] = self._plan_witness_group(
                ordered, scores, current, budget - protected_bytes)
            ordered = list(report['joint_plan']['selected'])
        if promotion_confirmation_windows > 1:
            proposals = set(ordered) - current
            self._proposal_streaks = {key: self._proposal_streaks.get(key, 0) + 1 for key in proposals}
            deferred = {key for key in proposals
                        if self._proposal_streaks[key] < promotion_confirmation_windows}
            report['deferred'] = sorted(deferred)
            ordered = [key for key in ordered if key not in deferred]
        ordered = sorted(protected) + ordered
        ordered.extend(sorted(current.difference(ordered, scores)))
        if report['joint_plan'] is not None or guarded:
            # Keep any remaining incumbents when a byte estimate prevents
            # a planned promotion from fitting during actual admission.
            ordered.extend(sorted(current.difference(ordered)))
        selected = {}
        used = 0
        for key in ordered:
            entry = entries[key]
            if key in current:
                candidate = {field: entry[field] for field in _WITNESS_FIELDS}
            else:
                remaining = budget - used
                if remaining <= entry.get('witness_rejected_budget', -1):
                    report['skipped_rejections'] += 1
                    continue
                report['probes'] += 1
                candidate, reads = _prepare_witness_cache(
                    state.events_by_id, self.supports[key], entry['rows'], remaining)
                report['event_reads'] += reads
                if candidate is None:
                    entry['witness_rejected_budget'] = remaining
            if candidate is None or candidate['witness_cache_bytes'] > budget - used:
                if key not in current:
                    report['rejected'] += 1
                continue
            selected[key] = candidate
            used += candidate['witness_cache_bytes']
        report['demoted'] = sorted(current - selected.keys())
        report['promoted'] = sorted(selected.keys() - current)
        for key in report['demoted']:
            for field in _WITNESS_FIELDS:
                entries[key].pop(field)
        for key in report['promoted']:
            entries[key].update(selected[key])
        self.index['witness_cache_bytes_used'] = used
        self._witness_order = tuple(selected)
        if incumbent_grace_windows:
            for key in report['demoted']:
                self._incumbent_active.pop(key, None)
        return report

    def _plan_witness_group(self, ordered, scores, current, budget):
        entries = self.index['entries']
        weights = {}
        for key in ordered:
            entry = entries[key]
            if key in current:
                weights[key] = entry['witness_cache_bytes']
            elif entry.get('witness_rejected_budget', -1) >= budget:
                weights[key] = budget + 1
            else:
                if 'witness_size_hint' not in entry:
                    entry['witness_size_hint'] = _estimate_witness_cache_bytes(
                        self.supports[key], entry['rows'])
                weights[key] = entry['witness_size_hint']
        best = ()
        rank = (0, 0, 0)
        for size in range(1, len(ordered) + 1):
            for subset in combinations(ordered, size):
                if sum(weights[key] for key in subset) > budget:
                    continue
                promotion_reads = sum(len(self.supports[key]) for key in subset if key not in current)
                candidate = (sum(scores[key] for key in subset),
                             sum(key in current for key in subset), -promotion_reads)
                if candidate > rank:
                    best, rank = subset, candidate
        return dict(selected=list(best), estimated_promotion_reads=-rank[2],
                    estimated_bytes=sum(weights[key] for key in best))

    def refresh(self, event_ids, *, dependencies_known=True, changed_support_ids=None,
                support_link_changes=None):
        """Refresh after reported edits; return a diagnostic dependency manifest.

        By default all support sets are checked. Pass changed_support_ids only
        when the caller has recorded every Primitive whose support set may have
        changed since the last refresh. An empty iterable declares no support
        edits. Primitive keys and object identities are checked in both modes.
        Unreported in-place support edits cannot be detected in recorded mode.
        With incremental_supports enabled, reported support edits and missing
        Event transitions can use scoped rebuilding when fan-out is small.
        Alternatively, supply a complete mapping from Primitive ID to
        (added Event IDs, removed Event IDs). This checks reported membership
        and cardinality, but cannot detect an omitted balanced replacement.
        """
        if type(dependencies_known) is not bool:
            raise ValueError('dependencies_known must be boolean')
        if isinstance(event_ids, (str, bytes)):
            raise ValueError('event_ids must be an iterable of IDs, not a string')
        ids = frozenset(event_ids)
        if any(not isinstance(eid, str) for eid in ids):
            raise ValueError('Event IDs must be strings')
        support_ids = None
        if changed_support_ids is not None:
            if isinstance(changed_support_ids, (str, bytes)):
                raise ValueError('changed_support_ids must be an iterable of Primitive IDs')
            support_ids = frozenset(changed_support_ids)
            if any(not isinstance(key, str) for key in support_ids):
                raise ValueError('Primitive IDs must be strings')
        link_changes = None
        if support_link_changes is not None:
            if not self.incremental_supports or support_ids is not None:
                raise ValueError('support_link_changes requires incremental_supports and no changed_support_ids')
            link_changes = {}
            for key, (added, removed) in support_link_changes.items():
                if isinstance(added, (str, bytes)) or isinstance(removed, (str, bytes)):
                    raise ValueError('support links must be collections of Event IDs')
                added, removed = frozenset(added), frozenset(removed)
                if not isinstance(key, str) or any(not isinstance(eid, str) for eid in added | removed):
                    raise ValueError('Primitive and Event IDs must be strings')
                link_changes[key] = added, removed
            support_ids = link_changes.keys()
        state, old = self.state, self.index
        affected = {key for eid in ids for key in self.reverse.get(eid, ())}
        reason = None
        support_checks = 0
        link_checks = 0
        support_updates = {}
        scoped_supports = self.incremental_supports and support_ids is not None
        if not dependencies_known:
            reason = 'unknown_dependencies'
        elif getattr(state, '_primitive_grounding_index', None) is not old:
            reason = 'index_replaced'
        elif state.structural_primitives.keys() != self.references.keys():
            reason = 'primitive_set_changed'
        elif support_ids is not None and not support_ids <= self.references.keys():
            reason = 'untracked_primitive'
        else:
            for key, primitive in state.structural_primitives.items():
                if primitive is not self.references[key]:
                    reason = 'primitive_or_support_changed'
                    break
                current = primitive.evidence_event_ids
                previous = self.supports[key]
                if link_changes is not None:
                    if key not in link_changes:
                        continue
                    added, removed = link_changes[key]
                    link_checks += len(added) + len(removed)
                    if (not added.isdisjoint(previous) or not added <= current
                            or not removed <= previous or not removed.isdisjoint(current)
                            or len(current) != len(previous) + len(added) - len(removed)):
                        reason = 'support_link_record_mismatch'
                        break
                    if added or removed:
                        support_updates[key] = added, removed
                        affected.add(key)
                elif support_ids is None or key in support_ids:
                    support_checks += len(current)
                    if current != previous:
                        if scoped_supports:
                            support_updates[key] = current - previous, previous - current
                            affected.add(key)
                            continue
                        reason = 'primitive_or_support_changed'
                        break
        supports_verified = reason is None and not support_updates
        witness_edits = {}
        support_work = None
        guard_work = None
        if reason is None:
            if any(
                eid not in self.reverse
                and not any(eid in added for added, _ in support_updates.values())
                for eid in ids
            ):
                reason = 'untracked_event'
            elif not scoped_supports and ids & old['missing_event_ids']:
                reason = 'missing_reference_changed'
            elif not scoped_supports and any(eid not in state.events_by_id for eid in ids):
                reason = 'event_deleted'
            else:
                total = sum(map(len, self.supports.values()))
                total += sum(len(added) - len(removed) for added, removed in support_updates.values())
                support_work = sum(len(state.structural_primitives[k].evidence_event_ids) for k in affected)
                guard_work = support_work
                if scoped_supports and (self.witness_delta_guard or support_work <= total * self.max_fraction):
                    witness_edits = self._witness_edits(affected, ids, support_updates)
                if self.witness_delta_guard:
                    for key, (entry, touched) in witness_edits.items():
                        supports = len(state.structural_primitives[key].evidence_event_ids)
                        # Rows still need projection into their lookup, even
                        # when very few Event records need to be read again.
                        guard_work -= supports - min(supports, len(entry['rows']) + len(touched))
                if guard_work > total * self.max_fraction:
                    reason = 'wide_fanout'
        report = dict(mode='partial', reason=reason, event_ids=sorted(ids),
                      affected_primitives=sorted(affected), support_checks=support_checks,
                      link_checks=link_checks,
                      reverse_links_added=0, reverse_links_removed=0,
                      witness_delta_entries=0,
                      support_work=support_work, guard_work=guard_work,
                      dependencies={eid: sorted(self.reverse.get(eid, ())) for eid in sorted(ids)})
        if reason is not None:
            rebuilt = self._rebuild()
            if supports_verified:
                # The new index tracks missing Events itself. The reverse map
                # includes those references and depends only on support sets.
                self.index = rebuilt
            else:
                self._capture()
            report.update(mode='full', event_reads=rebuilt['build_event_reads'],
                          rebuilt_primitives=len(rebuilt['entries']),
                          lookup_reuses=rebuilt['lookup_reuses'])
            if self.profile_build_cpu:
                report['build_cpu_profile'] = rebuilt['build_cpu_profile']
            return report
        if not affected:
            report.update(mode='noop', event_reads=0, rebuilt_primitives=0)
            return report
        untouched_bytes = sum(entry['lookup_bytes'] for k, entry in old['entries'].items() if k not in affected)
        total_budget = old['total_lookup_budget_bytes']
        remaining = None if total_budget is None else max(0, total_budget - untouched_bytes)
        view = SimpleNamespace(events_by_id=state.events_by_id,
                               structural_primitives={k: state.structural_primitives[k] for k in sorted(affected)})
        untouched_witness_bytes = sum(entry.get('witness_cache_bytes', 0)
                                      for k, entry in old['entries'].items() if k not in affected)
        witness_budget = self.witness_cache_budget_bytes
        witness_remaining = None if witness_budget is None else witness_budget - untouched_witness_bytes
        rebuilt = build_primitive_grounding(view, incremental=old['incremental'],
            lookup_budget_bytes=old['lookup_budget_bytes'], total_lookup_budget_bytes=remaining,
            allocation_policy=old['allocation_policy'], measure_payload=False,
            witness_count_min_supports=self.witness_count_min_supports,
            witness_cache_budget_bytes=witness_remaining, _witness_edits=witness_edits,
            _witness_order=self._witness_order, _lookup_entries=old['entries'],
            profile_cpu=self.profile_build_cpu)
        if scoped_supports:
            self._update_supports(support_updates, ids, rebuilt, report)
        # Replacing affected entries clears all their calibration and hit history,
        # even when joint rows happen to remain equal. Untouched entries survive.
        old['entries'].update(rebuilt['entries'])
        old['lookup_bytes_used'] = untouched_bytes + rebuilt['lookup_bytes_used']
        old['witness_cache_bytes_used'] = untouched_witness_bytes + rebuilt['witness_cache_bytes_used']
        old['signature_count'] = sum(len(e['rows']) for e in old['entries'].values())
        old['update_event_reads'] += rebuilt['build_event_reads']
        old['update_support_visits'] += sum(
            len(witness_edits[k][1]) if k in witness_edits else len(self.supports[k])
            for k in affected)
        old.update(payload_bytes=None, proposal=None, proposal_windows=0)
        report.update(event_reads=rebuilt['build_event_reads'], rebuilt_primitives=len(affected),
                      witness_delta_entries=len(witness_edits), lookup_reuses=rebuilt['lookup_reuses'])
        if self.profile_build_cpu:
            report['build_cpu_profile'] = rebuilt['build_cpu_profile']
        return report

    def _witness_edits(self, affected, ids, support_updates):
        edits = {}
        minimum = self.witness_count_min_supports
        if minimum is None:
            return edits
        for key in affected:
            entry = self.index['entries'][key]
            primitive = self.state.structural_primitives[key]
            if 'witness_counts' in entry and len(primitive.evidence_event_ids) >= minimum:
                added, removed = support_updates.get(key, ((), ()))
                edits[key] = entry, ids.intersection(self.supports[key]).union(added, removed)
        return edits

    def _update_supports(self, updates, event_ids, rebuilt, report):
        missing = self.index['missing_event_ids']
        reconsider = set(event_ids)
        for key, (added, removed) in updates.items():
            for eid in removed:
                bucket = self.reverse[eid]
                if isinstance(bucket, tuple):
                    del self.reverse[eid]
                else:
                    bucket.remove(key)
                    if len(bucket) == 1:
                        self.reverse[eid] = self._single_owner[bucket[0]]
                reconsider.add(eid)
                report['reverse_links_removed'] += 1
            for eid in added:
                self._add_reverse_link(eid, key)
                report['reverse_links_added'] += 1
            self.supports[key].difference_update(removed)
            self.supports[key].update(added)
            self.index['support_counts'][key] = len(self.supports[key])
        for eid in reconsider:
            if eid not in self.reverse or eid in self.state.events_by_id:
                missing.discard(eid)
        missing.update(rebuilt['missing_event_ids'])
