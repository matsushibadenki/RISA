"""Evaluate early challenges to learned rules before a delayed counterexample."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from experiments.candidate_value_evaluation import compact, ingest_table_events, timed
from experiments.confirmation_policy_evaluation import confirmation_reading
from experiments.factorized_table import IncrementalFactorizedTable, factorized_planner_view
from experiments.permission_acquisition import ObservationOffer, choose_observation
from experiments.permission_inference import MatchedAttempts, transition_scope
from experiments.prerequisite_confirmation import ConfirmationOffer, classify_confirmation
from experiments.versioned_confirmation import ConfirmationLedger, ConfirmationPacket
from risa.core.models import Event
from risa.core.state import RisaState, event_from_record
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import load_state, save_state

MANIFEST = Path(__file__).with_name("g3_active_refutation_manifest.json")
FROZEN = "5241d6de6611c3e4ab00fc274d91cd0cd766a46493cb0994886822c3bac43771"
ARMS = ("reactive", "fixed", "disagreement")
SHIELD = "shield"
ALTERNATIVE = "alternative"


def digest(value):
    return sha256(compact(value)).hexdigest()


class Review:
    """Track provisional doubts and independently confirmed rule changes."""

    def __init__(self, reference, minimum):
        self.offer = ConfirmationOffer("shield", SHIELD, True, 1)
        self.scope = transition_scope(reference)
        self.ledger = ConfirmationLedger(self.offer, self.scope)
        self.reference_id = reference.id
        self.minimum = minimum
        self.rows = []
        self.proposals = []
        self.detected = None
        self.settled = None
        self.spent = 0

    def observe(self, tick, packet, paid):
        if (packet.key.rpartition("/")[0] != self.reference_id
                or packet.pair.success.source != packet.origin):
            raise ValueError("review packet belongs to another rule")
        status = self.ledger.ingest(packet)
        if (self.detected is None and status == "current"
                and classify_confirmation(self.offer, packet.pair, self.scope) == "required"):
            self.detected = tick
        self.rows.append((tick, packet, paid))
        self.spent += paid
        if self.settled is None and self.ledger.decide(self.minimum).proof:
            self.settled = tick

    def decision(self):
        result = self.ledger.decide(self.minimum)
        if result.status == "required":
            return ALTERNATIVE, result.proof
        if result.status == "irrelevant":
            return "incumbent", result.proof
        return ("review" if self.detected is not None else "incumbent"), ()

    def snapshot(self):
        return dict(receipts=[[tick, asdict(packet), paid] for tick, packet, paid in self.rows],
                    proposals=self.proposals)

    @classmethod
    def restore(cls, reference, minimum, payload):
        review = cls(reference, minimum)
        for tick, raw, paid in payload["receipts"]:
            pair = raw["pair"]
            events = [event_from_record(pair[name]["id"], pair[name]) for name in ("success", "blocked")]
            attempts = MatchedAttempts(*events, pair["success_variables"], pair["blocked_variables"])
            review.observe(tick, ConfirmationPacket(**{**raw, "pair": attempts}), paid)
        review.proposals = payload["proposals"]
        return review


@dataclass(frozen=True)
class Probe:
    name: str
    shield_absent: bool

    def conditions(self):
        if self.shield_absent:
            return ([SHIELD], [])
        return ([SHIELD, "marker"], [SHIELD])


def fixture(seed):
    names = Random(seed).sample(range(100, 999), 3)
    action, finish, other = (f"process_{n}" for n in names)
    events = []
    reference = None
    for sample in range(3):
        base = f"world_{seed}_reference_{sample}"
        row = Event(base, len(events) + 1, base, action, target=f"{base}_target",
                    actor_roles=["operator"], target_roles=["device"], preconditions=["ready"],
                    observed_states_before=["ready"], observed_effects=["complete"],
                    episode_id=base, source=f"world_{seed}_original", before_state_observed=True)
        events.append(row)
        if reference is None:
            reference = row
        entity = f"world_{seed}_parallel_{sample}"
        events.extend((
            replace(row, id=f"{entity}_start", timestamp=len(events) + 1, actor=entity, target=f"{entity}_target",
                    source=entity, episode_id=entity, observed_effects=["primed"],
                    observed_states_before=["ready", SHIELD], preconditions=["ready", SHIELD]),
            replace(row, id=f"{entity}_finish", timestamp=len(events) + 2, actor=entity, target=f"{entity}_target",
                    source=entity, episode_id=entity, action=finish, preconditions=["primed"],
                    observed_states_before=["ready", SHIELD, "primed"]),
        ))
        neutral = f"world_{seed}_other_{sample}"
        events.append(replace(row, id=neutral, timestamp=len(events) + 1, actor=neutral,
                              target=f"{neutral}_target", episode_id=neutral, action=other))
    return action, finish, other, reference.id, events


def train(events):
    raw = RisaState()
    ingest_table_events(raw, events)
    view, _, _ = IncrementalFactorizedTable().refresh(raw, raw.events_by_id)
    return view


def views(state, action, finish):
    incumbent, alternative = {}, {}
    for key, row in state.structural_primitives.items():
        is_incumbent = row.input_conditions == {f"process:{action}"} and "complete" in row.output_states
        is_alternative = row.input_conditions == {f"process:{finish}"} or (
            row.input_conditions == {f"process:{action}"} and "primed" in row.output_states)
        if not is_alternative:
            incumbent[key] = row
        if not is_incumbent:
            alternative[key] = row
    return {"incumbent": factorized_planner_view(state, incumbent),
            ALTERNATIVE: factorized_planner_view(state, alternative)}


def plan(view, action, entity, states, *, role="operator", same_identity=False):
    return compose_to_effect(view, action, "complete", actor=entity, target=entity if same_identity else f"{entity}_target",
                             actor_roles=[role], target_roles=["device"], start_states=["ready", *states],
                             start_variables={}, max_steps=2, enable_candidate_concepts=False)


def select_probe(models, action, seed, tick, menu, guided):
    if not guided:
        return menu[0], (), 0
    observations, records = [], []
    for index, probe in enumerate(menu):
        outcomes = {name: [plan(view, action, f"proposal_{seed}_{tick}_{index}", states) for states in probe.conditions()]
                    for name, view in models.items()}
        signatures = {name: tuple(bool(result.primitive_ids) for result in pair) for name, pair in outcomes.items()}
        # Both endpoints must be positive in the baseline. A useful probe
        # distinguishes the model that needs the disputed prerequisite.
        left = frozenset(name for name, pattern in signatures.items() if pattern == (True, True))
        observations.append(ObservationOffer(index, left, 1))
        proofs = {name: sorted({eid for result in pair for rule_id in result.primitive_ids
                                for eid in models[name].structural_primitives[rule_id].evidence_event_ids})
                  for name, pair in outcomes.items()}
        records.append(dict(probe=probe.name, predicts={key: list(values) for key, values in signatures.items()},
                            support={name: {eid: 1 for eid in ids} for name, ids in proofs.items()}))
    choice = choose_observation(observations, models, budget=1, targeted=True)
    return menu[choice.id] if choice else menu[0], records, 4 * len(menu)


def physical(profile, tick, shield):
    primary_unrestricted = profile == "noisy" or tick == 0
    parallel_compensation = profile == "compensating"
    return primary_unrestricted or shield or parallel_compensation


def acquire(profile, protocol, reference, tick, probe, *, passive=False):
    baseline, contrast = probe.conditions()
    signal, = set(baseline) - set(contrast)
    source = ("external" if passive else "shared" if tick in protocol["shared_source_ticks"] else f"source_{tick}")
    noisy_report = profile == "noisy" and probe.shield_absent and source == "shared"
    blocked = not physical(profile, tick, not probe.shield_absent) or noisy_report
    anchor = replace(reference, observed_states_before=["ready", *baseline])
    label = f"{source}_{tick}_{probe.name}"
    pair = confirmation_reading(anchor, signal, reference.id, label, tick * 10 + 100, required=blocked)
    pair = replace(pair, success=replace(pair.success, source=source), blocked=replace(pair.blocked, source=source))
    return ConfirmationPacket(f"{reference.id}/{label}", 1, source, pair)


def result_panel(models, state, review, profile, tick, action, other, seed):
    active, proof = review.decision()
    rows = {}
    for name, start, shield, role, same in (("disputed", action, False, "operator", False),
                                           ("supported", action, True, "operator", False),
                                           ("wrong_role", action, False, "visitor", False),
                                           ("same_identity", action, False, "operator", True),
                                           ("unaffected", other, False, "operator", False)):
        allowed = role == "operator" and not same and (start == other or physical(profile, tick, shield))
        held = active == "review" and name == "disputed"
        model = models[ALTERNATIVE if start == action and active == ALTERNATIVE else "incumbent"]
        result = None if held else plan(model, start, f"heldout_{seed}_{name}", [SHIELD] if shield else [],
                                        role=role, same_identity=same)
        accepted = result is not None and bool(result.primitive_ids)
        status = ("hold" if held else "accept" if accepted else "reject")
        witnesses = {event_id: {"revision": 1, "record": state.events_by_id[event_id].to_dict()}
                     for key in result.primitive_ids
                     for event_id in sorted(state.structural_primitives[key].evidence_event_ids)} if accepted else {}
        rows[name] = dict(status=status, expected=allowed, result=None if result is None else result.to_dict(),
                          witnesses=witnesses, decision_version=2 if start == action and active == ALTERNATIVE else 1,
                          observations={packet.key: packet.revision for packet in proof} if start == action else {})
    counts = Counter({key: 0 for key in ("correct", "false_accepts", "holds", "valid_holds", "missed_valid")})
    for row in rows.values():
        held, accepted, allowed = row["status"] == "hold", row["status"] == "accept", row["expected"]
        counts.update(correct=not held and accepted == allowed, false_accepts=accepted and not allowed,
                      holds=held, valid_holds=held and allowed, missed_valid=allowed and not accepted and not held)
    return dict(counts), rows


def checkpoint(state, review, root, costs):
    timed(costs, "save", save_state, state, root)
    archive = root / "review.json"
    saved = timed(costs, "save", lambda: compact(review.snapshot()))
    timed(costs, "save", archive.write_bytes, saved)
    cold = timed(costs, "restore", load_state, root)
    receipt = timed(costs, "restore", lambda: json.loads(archive.read_bytes()))
    restored = timed(costs, "restore", Review.restore, cold.events_by_id[review.reference_id], review.minimum, receipt)
    assert compact(restored.snapshot()) == saved
    assert (restored.detected, restored.settled, restored.spent, restored.decision()) == (
        review.detected, review.settled, review.spent, review.decision())
    audit = root / "audit"
    save_state(cold, audit)
    native = (root / "state.json").read_bytes()
    assert native == (audit / "state.json").read_bytes()
    return cold, restored, [sha256(blob).hexdigest() for blob in (native, saved)]


def run_arm(protocol, profile, seed, arm, root):
    action, finish, other, reference_id, events = fixture(seed)
    costs, rows = {}, []
    state = timed(costs, "learn", train, events)
    review = Review(state.events_by_id[reference_id], protocol["minimum_independent_pairs"])
    models = timed(costs, "planner_views", views, state, action, finish)
    baseline_unaffected = None
    for tick in range(protocol["final_tick"] + 1):
        reference = state.events_by_id[reference_id]
        if tick == protocol["passive_tick"]:
            receipt = timed(costs, "observation", acquire, profile, protocol, reference, tick, Probe("external", True), passive=True)
            timed(costs, "review", review.observe, tick, receipt, False)
        selection, traces, planning = None, (), 0
        may_request = arm != "reactive" or review.detected is not None
        if tick and may_request and review.settled is None and review.spent < protocol["review_budget_pairs"]:
            contrast, ambient = Probe("contrast", True), Probe("ambient", False)
            menu = (ambient, contrast) if tick in protocol["fixed_ambient_ticks"] else (contrast, ambient)
            selection, traces, planning = timed(costs, "selection", select_probe,
                                               models, action, seed, tick, menu, arm == "disagreement")
            if traces:
                review.proposals.append(dict(tick=tick, selected=selection.name, predictions=traces))
            reading = timed(costs, "observation", acquire, profile, protocol, reference, tick, selection)
            timed(costs, "review", review.observe, tick, reading, True)
        active, proof = timed(costs, "review", review.decision)
        measured = timed(costs, "query", result_panel, models, state, review, profile, tick, action, other, seed)
        if baseline_unaffected is None:
            baseline_unaffected = measured[1]["unaffected"]
        assert measured[1]["unaffected"] == baseline_unaffected
        state, review, stored = checkpoint(state, review, root / str(tick), costs)
        models = timed(costs, "restore", views, state, action, finish)
        assert measured == timed(costs, "cold_query", result_panel, models, state, review, profile, tick, action, other, seed)
        if traces:
            assert (selection, traces, planning) == select_probe(models, action, seed, tick, menu, True)
        rows.append(dict(tick=tick, acquired=selection.name if selection else None,
                         comparisons=traces, selection_calls=planning, detected=review.detected, settled=review.settled,
                         active=active, false_withdrawal=active == ALTERNATIVE and profile != "delayed",
                         false_alert=review.detected == tick and profile != "delayed",
                         counts=measured[0], result=digest(measured[1]), proofs=[(p.key, p.revision) for p in proof],
                         snapshots=stored))
    return dict(rows=rows, costs=costs, charged=review.spent)


def summarize(protocol, worlds):
    summary = {}
    for profile in protocol["seeds"]:
        summary[profile] = {}
        for arm in ARMS:
            costs, counts = 0.0, Counter()
            group = [world["arms"][arm] for world in worlds if world["profile"] == profile]
            last = [track["rows"][-1] for track in group]
            for track in group:
                costs += sum(stage["cpu"] for stage in track["costs"].values())
                counts.update(charged=track["charged"])
                for row in track["rows"]:
                    counts.update(row["counts"])
                    counts.update(false_withdrawals=row["false_withdrawal"], false_alerts=row["false_alert"])
            summary[profile][arm] = dict(
                counts=counts, detected=[row["detected"] for row in last], settled=[row["settled"] for row in last],
                cpu=costs, cost=costs + counts["charged"] * protocol["pair_fee_ms"] / 1000,
                final=[row["counts"] for row in last])
    return summary


def pilot_gate(protocol, worlds):
    gate = protocol["pilot_gate"]
    for world in worlds:
        rows = world["arms"]["disagreement"]["rows"]
        proactive, reactive = rows[-1], world["arms"]["reactive"]["rows"][-1]
        if world["profile"] == "delayed":
            if any(proactive[key] is None or reactive[key] is None
                   or reactive[key] - proactive[key] < gate["minimum_tick_gain_over_reactive"]
                   for key in ("detected", "settled")):
                return False
        if sum(row["false_withdrawal"] for row in rows) > gate["max_false_withdrawals"]:
            return False
        if (world["profile"] == "noisy"
                and sum(row["counts"]["valid_holds"] for row in rows) > gate["max_valid_holds_from_noise_per_world"]):
            return False
        if gate["require_same_final_quality"] and proactive["counts"] != reactive["counts"]:
            return False
    return True


def semantic(worlds):
    return [(world["profile"], world["seed"], {name: track["rows"] for name, track in world["arms"].items()})
            for world in worlds]


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    source = MANIFEST.read_bytes()
    if sha256(source).hexdigest() != FROZEN:
        raise ValueError("registered active refutation workloads changed")
    protocol = json.loads(source)
    assert protocol["pairs_per_tick"] == 1
    if args.compare:
        first, second = (json.loads(path.read_bytes()) for path in (args.report, args.compare))
        assert first["manifest"] == second["manifest"] == FROZEN
        assert semantic(first["worlds"]) == semantic(second["worlds"])
        print(digest(semantic(first["worlds"])))
        return
    worlds = []
    for profile, seeds in protocol["seeds"].items():
        for index, seed in enumerate(seeds):
            offset = index % len(ARMS)
            with TemporaryDirectory() as root:
                arms = {name: run_arm(protocol, profile, seed, name, Path(root) / name)
                        for name in ARMS[offset:] + ARMS[:offset]}
            worlds.append(dict(profile=profile, seed=seed, arms=arms))
        print(f"Checked {profile}", flush=True)
    args.report.write_bytes(compact(dict(manifest=FROZEN, worlds=worlds, summary=summarize(protocol, worlds),
                                        pilot_gate=pilot_gate(protocol, worlds))) + b"\n")


if __name__ == "__main__":
    main()
