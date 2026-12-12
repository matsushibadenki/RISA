import json
import os
from pathlib import Path
import subprocess
import sys


def test_native_comparison_is_separate_and_reproducible_across_hash_seeds():
    # Hash randomization is fixed at interpreter startup. Exercise training,
    # planning and persistence together in a low-exposure adoption case.
    script = """
import json
from experiments.long_candidate_evaluation import MANIFEST, evaluate

manifest = json.loads(MANIFEST.read_text())
manifest.update(seeds=manifest['seeds'][:1], depths=[6], training_repeats=[1])
row, = evaluate(manifest, audit_native=True)
print(json.dumps(row['arms']))
"""
    runs = []
    for seed in ('0', '42'):
        output = subprocess.check_output(
            [sys.executable, '-c', script], cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, 'PYTHONHASHSEED': seed}, text=True)
        arms = json.loads(output)
        assert arms['native']['proposals'] == 0
        assert arms['native']['result_sha256'] == arms['off']['result_sha256']
        assert arms['native']['saved_bytes'] < arms['off']['saved_bytes']
        assert arms['off']['snapshot_sha256'] == arms['on']['snapshot_sha256']
        assert arms['native']['solved'] == 0
        assert arms['on']['solved'] == arms['table']['solved'] == 8
        assert all(not any(arm['negatives']) for arm in arms.values())
        runs.append({name: (arm['result_sha256'], arm['snapshot_sha256'], arm['work'])
                     for name, arm in arms.items()})
    assert runs[0] == runs[1]
