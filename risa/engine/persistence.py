from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from time import perf_counter, process_time

from risa.core.state import RisaState


class SnapshotValidationCache:
    """Remember one verified JSON text within the current runtime.

    Save still reads the previous file and compares its full text before
    reusing validation. Load always constructs and returns a fresh state.
    """

    __slots__ = ("_verified",)

    def __init__(self) -> None:
        self._verified: str | None = None


def _phase(profile, name, function, *args, **kwargs):
    if profile is None:
        return function(*args, **kwargs)
    cpu, wall = process_time(), perf_counter()
    try:
        return function(*args, **kwargs)
    finally:
        phase = profile.setdefault(name, {"cpu": 0.0, "wall": 0.0, "calls": 0})
        phase["cpu"] += process_time() - cpu
        phase["wall"] += perf_counter() - wall
        phase["calls"] += 1


def _restore(text, profile, prefix):
    payload = _phase(profile, f"{prefix}_decode", json.loads, text)
    return _phase(profile, f"{prefix}_restore", RisaState.from_dict, payload)


def _validate(text, verified, profile, prefix):
    if verified is not None and text == verified:
        if profile is not None:
            phase = profile.setdefault(f"{prefix}_hit", {"cpu": 0.0, "wall": 0.0, "calls": 0})
            phase["calls"] += 1
        return
    _restore(text, profile, prefix)


def save_state(
    state: RisaState, output_dir: str | Path, *, pretty: bool = False,
    validation_cache: SnapshotValidationCache | None = None, profile: dict | None = None,
) -> None:
    path = Path(output_dir)
    path.mkdir(parents=True, exist_ok=True)
    state_path = path / "state.json"
    backup_path = path / "state.json.bak"
    # Compact output avoids per-fragment Python formatting and enables the
    # standard encoder's optimized path. Preserve pretty output on request.
    formatting = {"indent": 2} if pretty else {"separators": (",", ":")}
    payload = _phase(profile, "export", state.to_dict)
    encoded = _phase(profile, "encode", json.dumps, payload, sort_keys=True, **formatting)
    del payload
    verified = validation_cache._verified if validation_cache is not None else None
    _validate(encoded, verified, profile, "new")

    if state_path.exists():
        existing = _phase(profile, "backup_read", state_path.read_text, encoding="utf-8")
        try:
            _validate(existing, verified, profile, "backup")
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
        else:
            if profile is None:
                _atomic_write(backup_path, existing)
            else:
                _atomic_write(backup_path, existing, profile=profile, prefix="backup")
    if profile is None:
        _atomic_write(state_path, encoded)
    else:
        _atomic_write(state_path, encoded, profile=profile, prefix="primary")
    if validation_cache is not None:
        validation_cache._verified = encoded


def load_state(
    output_dir: str | Path, *,
    validation_cache: SnapshotValidationCache | None = None, profile: dict | None = None,
) -> RisaState:
    directory = Path(output_dir)
    state_path = directory / "state.json"
    backup_path = directory / "state.json.bak"
    if not state_path.exists() and not backup_path.exists():
        return RisaState()

    primary_error: Exception | None = None
    if state_path.exists():
        try:
            text = _phase(profile, "load_read", state_path.read_text, encoding="utf-8")
            state = _restore(text, profile, "load")
        except (json.JSONDecodeError, TypeError, ValueError) as error:
            primary_error = error
        else:
            if validation_cache is not None:
                validation_cache._verified = text
            return state
    if backup_path.exists():
        text = _phase(profile, "load_backup_read", backup_path.read_text, encoding="utf-8")
        state = _restore(text, profile, "load_backup")
        if validation_cache is not None:
            validation_cache._verified = text
        return state
    assert primary_error is not None
    raise primary_error


def _atomic_write(path: Path, content: str, *, profile=None, prefix="primary") -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
        text=True,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            _phase(profile, f"{prefix}_write", handle.write, content)
            _phase(profile, f"{prefix}_flush", handle.flush)
            _phase(profile, f"{prefix}_fsync", os.fsync, handle.fileno())
        _phase(profile, f"{prefix}_replace", os.replace, temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)
