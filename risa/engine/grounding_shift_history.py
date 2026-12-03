"""An opt-in promotion gate based on completed correction windows."""
from collections import deque

from risa.engine.grounding_corrections import _correction_distribution_shifted


class CorrectionShiftHistory:
    """Track immediate returns and holds after shifts in comparable windows.

    Submit each completed window once, after refreshing the tracker. Start a
    new history when the window definition or Primitive population changes.
    Resolved episodes supply a smoothed rate, not a calibrated prediction.
    """

    def __init__(self, max_resolved_shifts=None):
        if max_resolved_shifts is not None and (
            type(max_resolved_shifts) is not int or max_resolved_shifts < 2
        ):
            raise ValueError('max_resolved_shifts must be at least two or None')
        self.previous = {}
        self.origin = None
        self.persisted = 0
        self.returned = 0
        self._resolved = None if max_resolved_shifts is None else deque(maxlen=max_resolved_shifts)

    def _record(self, sustained):
        if self._resolved is not None:
            if len(self._resolved) == self._resolved.maxlen:
                if self._resolved.popleft():
                    self.persisted -= 1
                else:
                    self.returned -= 1
            self._resolved.append(sustained)
        if sustained:
            self.persisted += 1
        else:
            self.returned += 1

    def rebalance(self, tracker, latest_counts):
        entries = tracker.index['entries']
        if any(key not in entries or type(count) is not int or count < 0
               for key, count in latest_counts.items()):
            raise ValueError('correction counts must be nonnegative integers for known Primitives')
        if getattr(tracker.state, '_primitive_grounding_index', None) is not tracker.index:
            raise ValueError('refresh grounding before rebalancing witness caches')

        latest = dict(latest_counts)
        previous = self.previous
        shifted = _correction_distribution_shifted(previous, latest)
        outcome = None
        if self.origin is not None and any(latest.values()):
            if not shifted:
                self._record(True)
                outcome = 'persisted'
            elif not _correction_distribution_shifted(self.origin, latest):
                self._record(False)
                outcome = 'returned'
            else:
                outcome = 'other'
        new_shift = shifted and outcome != 'returned'
        classified = self.persisted + self.returned
        numerator, denominator = self.persisted + 1, classified + 2
        withheld = new_shift and (classified < 2 or 3 * numerator < 2 * denominator)

        if withheld:
            report = dict(promoted=[], demoted=[], event_reads=0)
        else:
            report = tracker.rebalance_witness_caches_from_windows(
                previous, latest, suppress_stale=True, joint_selection=True)
        self.previous = latest
        self.origin = previous if new_shift else None
        return dict(report, withheld=withheld, new_shift=new_shift, outcome=outcome,
                    persistence_rate=numerator / denominator, resolved_shifts=classified)
