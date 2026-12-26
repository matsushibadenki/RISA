"""Compare bounded source and pivot statements before using a translated plan."""

from dataclasses import dataclass, replace
import re

from risa.evaluation.annotated_alarm_adapter import AlarmContext, Interpretation, normalized
from risa.evaluation.multilingual_events import Request
from risa.evaluation.scoped_alarm_adapter import (
    ScopedAlarmAdapter, _EN_TRAILING_SCOPE, _EXCLUDED_SCOPE, _LEADING_SCOPE, _SCOPE_NAMES,
)


_BOUNDARY = re.compile(r"[。!?;]+|\.(?=\s|$)")
UNCERTAIN = frozenset({"ambiguous_action", "unknown_action", "unresolved_reference", "ambiguous_reference", "ambiguous_scope"})


@dataclass(frozen=True)
class Clause:
    polarity: str
    scope: str
    action: str | None = None
    target: str | None = None


@dataclass(frozen=True)
class Decision:
    input: Interpretation
    reason: str
    may_confirm: bool = False
    source_request: Request | None = None


class TranslationCoverage:
    """Authorize a pivot only when ordered clauses and grounded identities agree."""

    def __init__(self, adapter: ScopedAlarmAdapter):
        self.adapter = adapter

    def clauses(self, language: str, utterance: str, context: AlarmContext) -> tuple[Clause, ...] | None:
        pieces = [piece.strip() for piece in _BOUNDARY.split(normalized(utterance)) if piece.strip()]
        clauses = []
        for piece in pieces:
            exclusion = _EXCLUDED_SCOPE[language].fullmatch(piece)
            if exclusion is not None:
                excluded_scope = _SCOPE_NAMES[language][exclusion[1]]
                if excluded_scope not in context.scopes:
                    return None
                clauses.append(Clause("exclude", excluded_scope))
                continue
            prefix = _LEADING_SCOPE[language].match(piece)
            explicit_scope = prefix or (_EN_TRAILING_SCOPE.search(piece) if language == "en" else None)
            if explicit_scope is None and len(context.scopes) != 1:
                return None
            scope = _SCOPE_NAMES[language][explicit_scope[1]] if explicit_scope else context.scopes[0]
            if scope not in context.scopes:
                return None
            # Scope is relaxed for extracting a signature, never for authorizing the request.
            parsed = self.adapter.convert(language, piece, replace(context, permitted_scope=scope))
            if parsed.request is None:
                return None
            clauses.append(Clause("act", scope, parsed.request.action, parsed.request.target))
        return tuple(clauses) if clauses else None

    def compare(self, language: str, source: str, original: AlarmContext,
                english: str, translated: AlarmContext) -> Decision:
        pivot = self.adapter.convert("en", english, translated)
        source_input = self.adapter.convert(language, source, original)
        if source_input.request is None:
            # A blocked source never gains permission through translation or a secondary confirmation.
            return Decision(source_input, "source_withheld")

        left = self.clauses(language, source, original)
        right = self.clauses("en", english, translated)
        if left is not None and left == right and source_input == pivot:
            return Decision(pivot, "matched")
        candidate = source_input.request
        if left is None or right is None:
            reason = "unresolved_clause"
        elif len(left) != len(right):
            reason = "clause_count"
        elif any((a.polarity, a.scope, a.action) != (b.polarity, b.scope, b.action) for a, b in zip(left, right, strict=True)):
            reason = "clause_semantics"
        else:
            reason = "reference_mismatch"
        return Decision(Interpretation("confirmation_required"), reason, True, candidate)
