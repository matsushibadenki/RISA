"""Bounded, origin-aware ordering for budgeted rule verification."""

from dataclasses import dataclass, field


@dataclass
class _RuleScore:
    interval: int
    carry: int
    votes: dict[str, int] = field(default_factory=dict)


class LocalRuleRanking:
    """Rank proposals using signed observations and a decaying history.

    Each of the first max_origins origins for a rule contributes at most one
    vote per interval. Conflicting observations from one origin cancel its
    vote for that interval. The bounded total halves toward zero per elapsed
    interval. Ties retain the supplied discovery order.
    """

    def __init__(self, max_origins: int):
        if type(max_origins) is not int or max_origins < 1:
            raise ValueError("max_origins must be a positive integer")
        self.max_origins = max_origins
        self.interval = 0
        self._rules: dict[str, _RuleScore] = {}

    def advance(self, interval: int) -> None:
        if type(interval) is not int or interval < self.interval:
            raise ValueError("ranking intervals must advance monotonically")
        self.interval = interval

    def _total(self, state: _RuleScore) -> int:
        value = state.carry + sum(state.votes.values())
        return max(-self.max_origins, min(self.max_origins, value))

    def _decay(self, value: int, elapsed: int) -> int:
        magnitude = abs(value) >> min(elapsed, self.max_origins.bit_length())
        return -magnitude if value < 0 else magnitude

    def observe(self, rule_id: str, origin: str, *, supported: bool) -> None:
        if not rule_id or not origin:
            raise ValueError("a local vote needs a rule and an origin")
        state = self._rules.get(rule_id)
        if state is None or state.interval != self.interval:
            state = _RuleScore(self.interval, self.score(rule_id))
            self._rules[rule_id] = state
        vote = 1 if supported else -1
        if origin in state.votes:
            if state.votes[origin] != vote:
                state.votes[origin] = 0
        elif len(state.votes) < self.max_origins:
            state.votes[origin] = vote

    def score(self, rule_id: str) -> int:
        state = self._rules.get(rule_id)
        return 0 if state is None else self._decay(self._total(state), self.interval - state.interval)

    def order(self, discovery_order):
        return sorted(discovery_order, key=lambda rule_id: -self.score(rule_id))

    def to_dict(self) -> dict:
        return {
            "max_origins": self.max_origins,
            "interval": self.interval,
            "rules": {
                rule_id: dict(interval=state.interval, carry=state.carry, votes=dict(state.votes))
                for rule_id, state in self._rules.items()
            },
        }

    @classmethod
    def from_dict(cls, data: dict) -> "LocalRuleRanking":
        ranking = cls(data["max_origins"])
        ranking.advance(data["interval"])
        for rule_id, record in data["rules"].items():
            state = _RuleScore(record["interval"], record["carry"], dict(record["votes"]))
            if (not 0 <= state.interval <= ranking.interval or abs(state.carry) > ranking.max_origins
                    or len(state.votes) > ranking.max_origins or set(state.votes.values()) - {-1, 0, 1}
                    or not rule_id or not all(state.votes)):
                raise ValueError("invalid local rule score")
            ranking._rules[rule_id] = state
        return ranking
