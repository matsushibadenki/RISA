import json

import pytest

from experiments.validated_rule_transfer import ValidatedRuleTransfer, archive_verified_rules
from experiments.validated_rule_transfer_evaluation import (
    MANIFEST, confirmation, keys, namespace, publish, run, train_donor,
)
from risa.core.state import RisaState


def test_matched_transfer_retains_corrected_results_and_proofs():
    manifest = json.loads(MANIFEST.read_bytes())
    donor = manifest["donors"][0]
    manifest["donors"] = [dict(donor, recipients=donor["recipients"][:1])]
    arms = run(manifest)[0]["recipients"][0]["arms"]
    assert arms["local"]["phases"]["corrected"]["score"]["missed"] == 0
    assert arms["fixed"]["phases"]["corrected"]["score"]["missed"] > 0
    assert (arms["scratch"]["phases"]["late_demonstrations"]["score"]
            == arms["local"]["phases"]["late_demonstrations"]["score"])


def test_transfer_rejects_ambiguous_maps_and_corrupt_admissions():
    manifest = json.loads(MANIFEST.read_bytes())
    spec = manifest["donors"][0]
    donor = archive_verified_rules(train_donor(manifest, spec))
    source_labels = namespace(spec["id"])
    world = spec["recipients"][0]
    labels = namespace(world)
    mapping = {source_labels[key]: value for key, value in labels.items()}
    with pytest.raises(ValueError, match="ambiguous"):
        ValidatedRuleTransfer(donor, dict(mapping, **{source_labels["token"]: labels["connected"]}))

    transfer = ValidatedRuleTransfer(donor, mapping)
    target = RisaState()
    source_id = next(key for key, row in transfer.projected.items()
                     if row.input_conditions == {f"process:{labels['authorize']}"})
    minimum = spec["minima"][0]
    panel = confirmation(manifest, world, 0, [minimum - 1, minimum], minimum)
    refs = publish(target, panel, 1)
    assert transfer.admit(target, source_id, keys(refs))
    assert not target.events_by_id
    payload = json.loads(json.dumps(transfer.to_dict()))
    payload["admissions"][source_id]["minimum"] = {labels["energy"]: minimum + 1}
    with pytest.raises(ValueError, match="does not match"):
        ValidatedRuleTransfer.from_dict(payload, target)
