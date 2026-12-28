"""Query-only restoration for the validated-Primitive evaluation planner."""

from collections.abc import Mapping
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

from risa.core.graph_store import GraphStore
from risa.core.state import CURRENT_SCHEMA_VERSION, RisaState, event_from_record, structural_primitive_from_record
from risa.engine.primitive_validation import invalidate_stale_primitive_validations


_PLANNER_FIELDS = {"schema_version", "graph", "structural_primitives", "exclusive_state_groups", "state_variable_specs",
                   "enable_candidate_discovery", "enable_long_candidate_discovery", "enable_numeric_candidate_links",
                   "target_role_readout_hops", "context_conditioned_role_refinement"}
_OBSERVATIONS = "primitive_validation_observations"


def state_bytes(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def evidence_bytes(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


class _LazyRecords(Mapping):
    def __init__(self, keys, load):
        self._keys = keys
        self._load = load
        self._loaded = {}

    def __iter__(self):
        return iter(self._keys)

    def __len__(self):
        return len(self._keys)

    def __contains__(self, key):
        return key in self._keys

    def __getitem__(self, key):
        if key not in self._loaded:
            if key not in self._keys:
                raise KeyError(key)
            self._loaded[key] = self._load(key)
        return self._loaded[key]

    @property
    def loaded(self):
        return len(self._loaded)


def _revision_headers(observations):
    return {key: {"revision": row.get("revision")} for key, row in observations.items()}


class _DeferredGraph:
    """The read-only composer needs graph adjacency only to find successors."""

    def __init__(self, records):
        self._records = records
        self._graph = None

    def outgoing(self, node_id):
        if self._graph is None:
            self._graph = GraphStore.from_dict(self._records)
            self._records = None
        return self._graph.outgoing(node_id)


def _query_state(model, events, observations, headers, *, defer_graph=False):
    if model.get("schema_version") != CURRENT_SCHEMA_VERSION or model.get("enable_candidate_discovery") is not False:
        raise ValueError("query-only checkpoints require the current schema with candidate discovery disabled")
    base = {key: value for key, value in model.items() if key in _PLANNER_FIELDS and key != "structural_primitives"}
    graph = base.pop("graph", {}) if defer_graph else None
    state = RisaState.from_dict(base)
    if defer_graph:
        state.graph = _DeferredGraph(graph)
    state.structural_primitives = {key: structural_primitive_from_record(key, row)
                                   for key, row in model["structural_primitives"].items()}
    state.events_by_id = events
    state.primitive_validation_observations = headers
    invalidate_stale_primitive_validations(state)
    state.primitive_validation_observations = observations
    return state


def restore_native_query(state_data, evidence, *, defer_graph=True):
    """Decode a full native snapshot once, materializing Event objects on demand."""
    records = state_data["events"]
    events = _LazyRecords(records, lambda key: event_from_record(key, records[key]))
    observations = state_data.get(_OBSERVATIONS, {})
    return _query_state(state_data, events, observations, _revision_headers(observations), defer_graph=defer_graph), evidence


def _member(section, key):
    return f"{section}/{key.encode().hex()}"


def build_archive(directory):
    """Build a disposable ZIP sidecar for a newly saved, immutable checkpoint."""
    directory = Path(directory)
    native = {name: (directory / name).read_bytes() for name in ("state.json", "evidence.json")}
    identity = {name: sha256(raw).hexdigest() for name, raw in native.items()}
    state, evidence = (json.loads(native[name]) for name in ("state.json", "evidence.json"))
    model = {key: state.pop(key) for key in _PLANNER_FIELDS if key in state}
    events = state.pop("events")
    headers = None
    observations = {}
    if _OBSERVATIONS in state:
        observations = state.pop(_OBSERVATIONS)
        headers = _revision_headers(observations)
    target = directory / "query-evidence.zip"
    handle = NamedTemporaryFile(dir=directory, prefix=".query-evidence.", delete=False)
    pending = Path(handle.name)
    try:
        with handle:
            with ZipFile(handle, "w") as archive:
                for name, value in (("identity", identity), ("model", model), ("remainder", state), ("revisions", headers)):
                    archive.writestr(name, state_bytes(value))
                for section, rows in (("events", events), ("observations", observations), *evidence.items()):
                    for key, row in sorted(rows.items()):
                        archive.writestr(_member(section, key), evidence_bytes(row))
            handle.flush()
            os.fsync(handle.fileno())
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    return identity


class ArchivedEvidence:
    """Read an archive for the exact immutable snapshot identified by its writer."""

    def __init__(self, archive, identity):
        self._archive = archive
        self.bytes_read = 0
        if self.read("identity") != identity:
            raise ValueError("archive and checkpoint identity do not agree")
        self._keys = {section: {} for section in ("events", "observations", "training", "validation")}
        members = archive.namelist()
        if len(set(members)) != len(members):
            raise ValueError("duplicate checkpoint archive member")
        for member in members:
            section, separator, encoded = member.partition("/")
            if separator:
                self._keys[section][bytes.fromhex(encoded).decode()] = member

    def read(self, member):
        payload = self._archive.read(member)
        self.bytes_read += len(payload)
        return json.loads(payload)

    def _records(self, section):
        return {key: self.read(member) for key, member in self._keys[section].items()}

    def query(self):
        members = self._keys
        headers = self.read("revisions") or {}
        if headers.keys() != members["observations"].keys():
            raise ValueError("archive observation revisions are incomplete")
        events = _LazyRecords(members["events"], lambda key: event_from_record(key, self.read(members["events"][key])))

        def lazy(section):
            return _LazyRecords(members[section], lambda key: self.read(members[section][key]))

        state = _query_state(self.read("model"), events, lazy("observations"), headers)
        return state, {section: lazy(section) for section in ("training", "validation")}

    def native_files(self):
        state = {**self.read("model"), **self.read("remainder"), "events": self._records("events")}
        if self.read("revisions") is not None:
            state[_OBSERVATIONS] = self._records("observations")
        evidence = {section: self._records(section) for section in ("training", "validation")}
        return {"state.json": state_bytes(state), "evidence.json": evidence_bytes(evidence)}
