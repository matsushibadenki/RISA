"""Compare single and independent confirmation on fixed faulty observation streams."""
import argparse
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
from time import process_time

from experiments.blind_permission_evaluation import sample_evidence
from experiments.competing_signatures_evaluation import OPTIONS, measure
from experiments.confirmation_policy_evaluation import build_world, confirmation_reading
from experiments.conjunctive_permission import relearn_conjunction
from experiments.discovered_plan_evaluation import compare_roundtrip
from experiments.factorized_table import IncrementalFactorizedTable
from experiments.permission_inference import Correction
from experiments.permission_recovery_evaluation import read_protocol, verify_disjoint
from experiments.plan_payback_evaluation import comparable_payload
from experiments.targeted_permission_evaluation import reconcile, replay_archived
from experiments.versioned_confirmation import ConfirmationLedger, ConfirmationPacket
from risa.core.state import RisaState
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_versioned_confirmation_manifest.json")


def build_stream(scene, scenario, condition):
    """Materialize requests before either policy consumes any packets."""
    offer = next(offer for offer in scene.offers if offer.name == "suspect")
    reference = scene.discovery[0][0].success
    truth = condition == "required"

    def packet(key, origin, revision=1, *, wrong=False, missing=False, minimum_revision=0):
        pair = confirmation_reading(reference, offer.signal, scene.world, f"versioned_{key}",
                                    len(scene.history) + 300 + 2 * (ord(key) - ord("a")),
                                    required=truth != wrong)
        if missing:
            pair = replace(pair, blocked=replace(pair.blocked, before_state_observed=False))
        return ConfirmationPacket(key, revision, origin, pair, minimum_revision)

    a = packet("a", "origin_a", wrong=scenario in {"wrong", "shared", "common_mode"},
               missing=scenario == "missing")
    b = packet("b", "origin_a" if scenario == "shared" else "origin_b",
               wrong=scenario in {"shared", "common_mode"}, missing=scenario == "unavailable")
    fresh = packet("c", "origin_fresh", missing=scenario == "unavailable")
    passive = ()
    if scenario == "stale":
        a = packet("a", "origin_a", wrong=True, minimum_revision=2)
        second = (packet("a", "origin_a", revision=2, minimum_revision=2), b, a)
    else:
        second = (b,)
    if scenario == "revised":
        # The provider's more recent revision lacks a required snapshot.
        # A late repeat of the previously complete version follows it.
        passive = (packet("a", "origin_a", revision=2, missing=True), a)
    return offer, {"first": (a,), "second": second, "fresh": (fresh,)}, passive


def versioned_pair(packet):
    def pin(event):
        return replace(event, id=f"{event.id}:r{packet.revision}", source=f"{event.source}:{packet.origin}:r{packet.revision}")
    return replace(packet.pair, success=pin(packet.pair.success), blocked=pin(packet.pair.blocked))


def learn_rule(scene, history, discovery, seed_decisions, verdict, archive, limits):
    withdrawn = seed_decisions[scene.scope]
    if verdict.proof:
        proven = [versioned_pair(packet) for packet in verdict.proof]
        matched = [*discovery, *(pair for pair in proven if pair.comparable())]
        decision = relearn_conjunction(history, matched, scene.scope, withdrawn, **limits)
        evidence = {event.id for pair in proven for event in (pair.success, pair.blocked)}
        decision = replace(decision, observations=tuple(sorted(set(decision.observations) | evidence)))
    else:
        decision = Correction("withheld", excluded=withdrawn.excluded)
    selected = dict(seed_decisions)
    selected[scene.scope] = decision
    additions, excluded = reconcile(selected, archive)
    return decision, additions, excluded


def save_stream(discovery, deliveries, receipts, required):
    packets = [packet for batch in deliveries for packet in batch]
    delivery_sizes = [len(batch) for batch in deliveries]
    headers = [dict(key=packet.key, revision=packet.revision, origin=packet.origin,
                    minimum_revision=packet.minimum_revision) for packet in packets]
    metadata = dict(required_confirmations=required, receipts=receipts, packets=headers,
                    delivery_sizes=delivery_sizes)
    sizes = [len(discovery), *delivery_sizes]
    ledger, restored = sample_evidence([*discovery, *(packet.pair for packet in packets)],
                                       batch_sizes=sizes, metadata=metadata)
    restored_packets = tuple(ConfirmationPacket(pair=pair, **fields) for pair, fields in zip(
        restored[len(discovery):], ledger["metadata"]["packets"], strict=True,
    ))
    return ledger, restored[:len(discovery)], restored_packets


def seed_decisions(scene, history, discovery, minimum):
    counts = [len(part) for part in scene.discovery[:2]]
    return replay_archived(history, discovery[:sum(counts)], counts, minimum)[:2]


def evaluate_policy(protocol, wide, scene, state, initial_cpu, offer, requests, passive, name):
    start = process_time()
    required = protocol["required_confirmations"][name]
    limits = dict(minimum_pairs=wide["minimum_pairs"], maximum_width=wide["maximum_width"],
                  maximum_predicates=wide["maximum_predicates"], inclusion_minimal=True)
    discovery = [pair for group in scene.discovery for pair in group]
    base, archive = seed_decisions(scene, scene.history, discovery, limits["minimum_pairs"])
    index = IncrementalFactorizedTable()
    source = RisaState(graph=state.graph, state_variable_specs=state.state_variable_specs,
                       exclusive_state_groups=state.exclusive_state_groups,
                       events_by_id={**state.events_by_id, **archive})
    index.refresh(source, source.events_by_id)
    total = initial_cpu + process_time() - start
    ledger = ConfirmationLedger(offer, scene.scope)
    request_prices = protocol["request_prices"]
    budget = protocol["followup_budget"]
    spent, receipts, deliveries, outputs = set(), [], [], []

    for phase in protocol["checkpoint_order"]:
        start = process_time()
        incoming = []
        intake = []

        def receive(packets):
            incoming.extend(packets)
            intake.extend(ledger.ingest(packet) for packet in packets)

        if phase == "passive_delivery":
            receive(passive)
        else:
            choices = ("first", "second") if phase == "cheap_requests" else ("first", "second", "fresh")
            for request in choices:
                if ledger.decide(required).proof:
                    break
                if request in spent or request_prices[request] > budget:
                    continue
                spent.add(request)
                budget -= request_prices[request]
                receipts.append([request, request_prices[request]])
                receive(requests[request])
        verdict = ledger.decide(required)
        acquisition_cpu = process_time() - start
        deliveries.append(incoming)
        start = process_time()
        decision, additions, excluded = learn_rule(scene, scene.history, discovery, base, verdict, archive, limits)
        source.events_by_id.update((event.id, event) for event in additions)
        view, touched, rebuilt = index.refresh(source, [e.id for e in additions], excluded_event_ids=excluded)
        assert not rebuilt
        fit_cpu = process_time() - start
        snapshot, raw_discovery, raw_deliveries = save_stream(discovery, deliveries, receipts, required)

        def audit(restored):
            old = [restored.events_by_id[e.id] for e in scene.history]
            replayed_base, replayed_archive = seed_decisions(scene, old, raw_discovery, limits["minimum_pairs"])
            replay = ConfirmationLedger(offer, scene.scope)
            restored_required = snapshot["metadata"]["required_confirmations"]
            offset = 0
            for size in snapshot["metadata"]["delivery_sizes"]:
                for reading in raw_deliveries[offset:offset + size]:
                    replay.ingest(reading)
                offset += size
                replayed_verdict = replay.decide(restored_required)
                replayed_decision, _, replayed_excluded = learn_rule(
                    scene, old, raw_discovery, replayed_base, replayed_verdict, replayed_archive, limits,
                )
            assert offset == len(raw_deliveries)
            assert (replayed_verdict, replayed_decision, replayed_archive, replayed_excluded) == (
                verdict, decision, archive, excluded,
            )
            ids = {eid for row in restored.structural_primitives.values() for eid in row.evidence_event_ids}
            assert ids == restored.events_by_id.keys() - excluded
            assert all(restored.events_by_id[eid] == event for eid, event in archive.items())
            return measure(restored, scene.truths, scene.actions, scene.panel, enabled=False,
                           audit_cases=scene.audit_cases)

        quality = compare_roundtrip(view, audit)
        assert quality["over_budget"] == 0
        assert all(case.control == "missing_suspect" for (_, case), flag
                   in zip(scene.panel, quality["false_flags"], strict=True) if flag)
        latest_variant = scene.affected_variant
        wrong_holds = sum(variant == latest_variant and case.control == "valid" and not result["primitive_ids"]
                          for (variant, case), result in zip(scene.panel, quality["results"], strict=True))
        total += (acquisition_cpu + fit_cpu + snapshot["evidence_save_cpu"] + snapshot["evidence_restore_cpu"]
                  + sum(quality[k] for k in ("query_cpu", "save_cpu", "restore_cpu")))
        proof = [(packet.key, packet.revision, packet.origin) for packet in verdict.proof]
        outputs.append(dict(phase=phase, verdict=verdict.status, status=decision.status, proof=proof,
                            observations=decision.observations, excluded=sorted(excluded), intake=intake,
                            receipts=[*receipts], followup_units=protocol["followup_budget"] - budget,
                            observation_units=scene.common_units + protocol["followup_budget"] - budget,
                            fresh_purchased="fresh" in spent,
                            fresh_complete="fresh" in spent and requests["fresh"][0].pair.comparable_inputs(),
                            wrong_holds=wrong_holds, quality=quality, ledger=snapshot,
                            touched=touched, fit_cpu=fit_cpu, acquisition_cpu=acquisition_cpu, total_cpu=total))
    return dict(policy=name, stages=outputs)


def evaluate_world(protocol, prior, wide, blind, base, family, scenario, condition, seed, ordinal):
    scene = build_world(prior, wide, blind, base, family,
                        dict(condition=condition, seed=seed, guard_position=ordinal % 4, reservation="suspect"))
    offer, requests, passive = build_stream(scene, scenario, condition)
    evidence = [event for packets in [*requests.values(), passive] for packet in packets
                for event in (packet.pair.success, packet.pair.blocked)]
    verify_disjoint(scene.history + evidence, [(scene.panel, [])])
    start = process_time()
    trained = train_events(RisaState(), scene.history, OPTIONS)
    initial_cpu = process_time() - start
    names = ("single", "independent")
    if sum(scene.world.encode()) % 2:
        names = names[::-1]
    arms = [evaluate_policy(protocol, wide, scene, trained, initial_cpu, offer, requests, passive, name)
            for name in names]
    arms.sort(key=lambda item: item["policy"])
    for first, second in zip(*(arm["stages"] for arm in arms), strict=True):
        assert all(a == b for (v, _), a, b in zip(scene.panel, first["quality"]["results"],
                   second["quality"]["results"], strict=True) if v != scene.affected_variant)
    return dict(world=scene.world, scenario=scenario, condition=condition, arms=arms,
                controls=dict(Counter(query.control for _, query in scene.panel)))


def evaluate(protocol):
    prior = read_protocol(MANIFEST.with_name(protocol["confirmation_manifest"]), protocol["confirmation_sha256"])
    probe = read_protocol(MANIFEST.with_name(prior["probe_manifest"]), prior["probe_sha256"])
    wide = read_protocol(MANIFEST.with_name(probe["wide_manifest"]), probe["wide_sha256"])
    previous = read_protocol(MANIFEST.with_name(wide["previous_manifest"]), wide["previous_sha256"])
    blind = read_protocol(MANIFEST.with_name(previous["blind_manifest"]), previous["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    return [evaluate_world(protocol, prior, wide, blind, base, family, scenario, condition, seed, ordinal)
            for family in base["families"] for ordinal, (scenario, conditions) in enumerate(protocol["seeds"].items())
            for condition, seed in conditions.items()]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if args.compare:
        left, right = (json.loads(path.read_text()) for path in (args.output, args.compare))
        if comparable_payload(left) != comparable_payload(right):
            raise SystemExit("non-timing results differ")
        print(len(left), "worlds match")
    else:
        report = evaluate(json.loads(MANIFEST.read_text()))
        for scenario in dict.fromkeys(row["scenario"] for row in report):
            for policy in ("single", "independent"):
                results = [a["stages"][-1] for row in report if row["scenario"] == scenario
                           for a in row["arms"] if a["policy"] == policy]
                print(scenario, policy, sum(row["followup_units"] for row in results),
                      sum(row["quality"]["solved"] for row in results),
                      sum(row["quality"]["false_accepts"] for row in results),
                      sum(row["wrong_holds"] for row in results))
        args.output.write_text(json.dumps(report, sort_keys=True) + "\n")
