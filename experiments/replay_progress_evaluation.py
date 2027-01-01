"""Compare global and component progress bounds for fixed shared-resource replay."""

from argparse import ArgumentParser
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from random import Random
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter, process_time

from experiments.shared_resource_replay_evaluation import GlobalReplay, setup
from risa.core.state import RisaState
from risa.engine.ordered_transitions import TransitionRecord
from risa.engine.persistence import load_state, save_state
from risa.engine.shared_resource_replay import SharedResourceReplay, SharedResourceState

MANIFEST = Path(__file__).with_name("g3_replay_progress_manifest.json")
FROZEN = "819fd7c1b3beeac2592611bc016b3e54593a8e131433ec6fbb9d31c87449ec2e"


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def timed(costs, stage, operation, *args):
    cpu, wall = process_time(), perf_counter()
    value = operation(*args)
    delta = process_time() - cpu, perf_counter() - wall
    total = costs[stage]
    for i, elapsed in enumerate(delta):
        total[i] += elapsed
    return value


@dataclass(frozen=True)
class Frame:
    arrival: int
    source: str
    records: tuple[TransitionRecord, ...] = ()
    through: int | None = None
    sequence: int = 0


def component_options(options, width):
    entities = sorted(options["bindings"])
    result = {}
    for start in range(0, len(entities), width):
        members = entities[start:start + width]
        bindings = {entity: options["bindings"][entity] for entity in members}
        pools = {name: options["pools"][name] for entry in bindings.values() for name in entry.values()}
        result[members[0]] = dict(bindings=bindings, pools=pools, initial_variables=options["initial_variables"])
    used_pools = [pool for group in result.values() for pool in group["pools"]]
    if len(used_pools) != len(set(used_pools)):
        raise ValueError("a shared pool crosses replay components")
    return result


class ProgressReplay:
    """Prototype for a fixed, producer-certified prefix of an ordered log.

    Each source owns one entity. Watermarks cover all previously delivered
    frames from that source, including revisions. A different causal position or
    revision under a seal requires a new certification scope.
    """

    def __init__(self, world, groups, query_period, mode):
        if mode not in ("global", "scoped") or query_period < 1:
            raise ValueError("expected a replay mode and a positive query period")
        self.world = world
        self.groups = groups
        self.query_period = query_period
        self.mode = mode
        self.owner = {source: key for key, options in groups.items() for source in options["bindings"]}
        self.progress = dict.fromkeys(self.owner, -1)
        self.next_frame = dict.fromkeys(self.owner, 0)
        self.next_query = dict.fromkeys(groups, query_period - 1)
        self.logs = {key: SharedResourceReplay(world, **options, checkpoint_budget_bytes=256 * 1024)
                     for key, options in groups.items()}
        self.latest = {}
        self.pending = {key: defaultdict(dict) for key in groups}

    def receive(self, frame):
        source = frame.source
        component = self.owner[source]
        if frame.sequence != self.next_frame[source]:
            raise ValueError("producer frame is missing or out of sequence")
        watermark = self.progress[source]
        if frame.through is not None and frame.through < watermark:
            raise ValueError("producer progress went backwards")
        changes = {}
        for record in frame.records:
            if record.entity != source or record.rule_id not in self.world.structural_primitives:
                raise ValueError("record violates its producer scope")
            prior = changes.get(record.event_id, self.latest.get(record.event_id))
            if prior is not None:
                if (prior.entity, prior.position) != (record.entity, record.position):
                    raise ValueError("producer and position are fixed for an event ID")
                if record == prior or record.revision < prior.revision:
                    continue
                if record.revision == prior.revision:
                    raise ValueError("conflicting event revision")
            if record.position <= watermark:
                raise ValueError("new information contradicts published completeness")
            changes[record.event_id] = record
        self.next_frame[source] += 1
        for record in changes.values():
            self.latest[record.event_id] = record
            self.pending[component][record.position][record.event_id] = record
        if frame.through is None or frame.through == watermark:
            return []
        self.progress[source] = frame.through
        if self.mode == "global":
            ready = min(self.progress.values())
            if ready < next(iter(self.next_query.values())):
                return []
            lanes = ((key, ready) for key in self.groups)
        else:
            ready = min(self.progress[parent] for parent in self.groups[component]["bindings"])
            lanes = ((component, ready),)
        results = []
        for key, frontier in lanes:
            lane, log = self.pending[key], self.logs[key]
            while self.next_query[key] <= frontier:
                cut = self.next_query[key]
                offsets = range(cut - self.query_period + 1, cut + 1)
                for position in offsets:
                    for record in sorted(lane.pop(position, {}).values(), key=lambda row: row.event_id):
                        log.submit(record)
                results.append((key, cut, frame.arrival, log.states()))
                self.next_query[key] += self.query_period
        return results

    def to_dict(self):
        return dict(progress=self.progress, next_frame=self.next_frame, next_query=self.next_query,
                    pending={key: [asdict(record) for pos in sorted(lane)
                                   for _, record in sorted(lane[pos].items())]
                             for key, lane in self.pending.items()},
                    logs={key: log.to_dict() for key, log in self.logs.items()})

    @classmethod
    def restore(cls, world, groups, query_period, mode, payload):
        replay = cls(world, groups, query_period, mode)
        replay.progress = payload["progress"]
        replay.next_frame = payload["next_frame"]
        replay.next_query = payload["next_query"]
        for key, records in payload["pending"].items():
            log = SharedResourceReplay.from_dict(world, payload["logs"][key], checkpoint_budget_bytes=256 * 1024)
            replay.logs[key] = log
            for row in payload["logs"][key]["records"]:
                record = TransitionRecord(**row)
                replay.latest[record.event_id] = record
            for row in records:
                record = TransitionRecord(**row)
                replay.pending[key][record.position][record.event_id] = record
                replay.latest[record.event_id] = record
        return replay


def fixture(study, width, density, delay):
    world, options = setup(dict(entities=study["entities"], component_size=width))
    world = RisaState.from_dict(world.to_dict())
    rng = Random(f"{study['seed']}/{width}/{density}")
    rules = ("idle", "drain", "add", "move-e", "move-s")
    size = study["publication_period"]
    frames, final = [], []
    for index, source in enumerate(sorted(options["bindings"])):
        lag = delay if index == study["entities"] - 1 else 0
        for start in range(0, study["steps"], size):
            end = start + size - 1
            records, original = [], None
            for position in range(start, end + 1):
                if position != start and rng.randrange(100) >= density:
                    continue
                record = TransitionRecord(f"{source}/{position}", source, position, rng.choice(rules))
                if position == start and index % 3 == 0:
                    original = record
                    updated = rules[(rules.index(record.rule_id) + 1) % len(rules)]
                    record = replace(record, revision=1, rule_id=updated)
                records.append(record)
            declared = end + lag
            if original is not None:
                # A future-position preview and its eventual replacement precede the seal.
                frames.append(Frame(declared - 1, source, (original,)))
            frames.append(Frame(declared, source, tuple(records), end))
            if original is not None:
                frames.append(Frame(declared + 1, source, (original, records[0])))
            final.extend(records)
    sequences = defaultdict(int)
    ordered = []
    for frame in sorted(frames, key=lambda row: row.arrival):
        ordered.append(replace(frame, sequence=sequences[frame.source]))
        sequences[frame.source] += 1
    return world, options, ordered, final


def reference(world, options, groups, final, study):
    replay = GlobalReplay(world, **options)
    events = sorted(final, key=lambda row: (row.position, row.event_id))
    result = {}
    pending = iter(events)
    record = next(pending, None)
    for cut in range(study["query_period"] - 1, study["steps"], study["query_period"]):
        while record is not None and record.position <= cut:
            replay.submit(record)
            record = next(pending, None)
        state = replay.states()
        for key, group in groups.items():
            result[key, cut] = SharedResourceState(
                tuple(item for item in state.entities if item[0] in group["bindings"]),
                tuple(item for item in state.pools if item[0] in group["pools"]),
            )
    return result


def trial(world, groups, frames, study, mode, root):
    costs = defaultdict(lambda: [0.0, 0.0])
    replay = timed(costs, "setup", ProgressReplay, world, groups, study["query_period"], mode)
    results = {}
    peak = 0
    mid = len(frames) // 2
    checkpoints = []
    for index, frame in enumerate(frames):
        released = timed(costs, "receive_and_replay", replay.receive, frame)
        for key, cut, arrival, result in released:
            assert (key, cut) not in results
            results[key, cut] = (arrival - cut, result)
        peak = max(peak, sum(len(records) for lane in replay.pending.values() for records in lane.values()))
        if index not in (mid, len(frames) - 1):
            continue
        path = root / str(index)
        timed(costs, "save", save_state, world, path)
        log = path / "progress.json"
        saved = timed(costs, "save", lambda: encode(replay.to_dict()))
        timed(costs, "save", log.write_bytes, saved)
        restored_world = timed(costs, "restore", load_state, path)
        restored = timed(costs, "restore", lambda: ProgressReplay.restore(
            restored_world, groups, study["query_period"], mode, json.loads(log.read_bytes())))
        assert saved == encode(restored.to_dict())
        audit_path = path / "audit"
        save_state(restored_world, audit_path)
        assert (path / "state.json").read_bytes() == (audit_path / "state.json").read_bytes()
        checkpoints.append(sha256(saved).hexdigest())
        replay = restored
    assert all(not lane for lane in replay.pending.values())
    full = replay.to_dict()
    return results, dict(latency=sum(delay for delay, _ in results.values()),
                         max_delay=max(delay for delay, _ in results.values()), peak_pending=peak,
                         snapshots=checkpoints, native_log=sha256(encode(full["logs"])).hexdigest(),
                         costs=dict(costs))


def compare(study):
    data = []
    for width, density, delay in product(study["component_sizes"], study["event_density_percent"], study["straggler_delays"]):
        world, options, frames, final = fixture(study, width, density, delay)
        groups = component_options(options, width)
        oracle = reference(world, options, groups, final, study)
        rows = {"global": [], "scoped": []}
        for pair in range(study["timed_rounds"]):
            with TemporaryDirectory() as root:
                modes = tuple(rows) if pair % 2 == 0 else tuple(reversed(rows))
                for name in modes:
                    outputs, metrics = trial(world, groups, frames, study, name, Path(root) / name)
                    assert {key: result for key, (_, result) in outputs.items()} == oracle
                    rows[name].append(metrics)
            assert rows["scoped"][-1]["native_log"] == rows["global"][-1]["native_log"]
        data.append(dict(width=width, density=density, straggler_delay=delay, queries=len(oracle),
                         frames=len(frames), arms=rows,
                         oracle=sha256(encode([(key, cut, asdict(result))
                                               for (key, cut), result in sorted(oracle.items())])).hexdigest()))
    return data


def semantic(data):
    return [{**row, "arms": {name: [{k: v for k, v in run.items() if k != "costs"} for run in runs]
                             for name, runs in row["arms"].items()}} for row in data]


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    source = MANIFEST.read_bytes()
    if sha256(source).hexdigest() != FROZEN:
        raise ValueError("registered replay progress workloads changed")
    if args.compare:
        first, second = (json.loads(path.read_bytes()) for path in (args.output, args.compare))
        assert first["manifest"] == second["manifest"] == FROZEN
        assert semantic(first["worlds"]) == semantic(second["worlds"])
        print(sha256(encode(semantic(first["worlds"]))).hexdigest())
        return
    data = compare(json.loads(source))
    for row in data:
        costs = {mode: round(median(sum(phase[0] for phase in run["costs"].values()) for run in runs) * 1000, 2)
                 for mode, runs in row["arms"].items()}
        print(row["width"], row["density"], row["straggler_delay"], costs, flush=True)
    args.output.write_bytes(encode(dict(manifest=FROZEN, worlds=data)) + b"\n")


if __name__ == "__main__":
    main()
