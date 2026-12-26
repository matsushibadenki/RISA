"""Bounded utterance-to-Event input for the G3.4 alarm-domain audit."""

from dataclasses import dataclass
import re
from unicodedata import normalize

from risa.evaluation.multilingual_events import Request


BASE = {
    "en": {"alarm_set": ("set an alarm", "set alarm", "set my alarm", "alarm set"),
           "alarm_remove": ("cancel", "remove")},
    "ja": {"alarm_set": ("設定",), "alarm_remove": ("キャンセル", "解除")},
    "zh-Hans": {"alarm_set": ("设置",), "alarm_remove": ("取消", "关闭")},
}
_NEGATION = {
    "en": re.compile(r"\b(?:not|never|\w+n['’]t)\b"),
    "ja": re.compile(r"(?:ない|せず|するな|禁止)"),
    "zh-Hans": re.compile(r"(?:不|别|禁止)"),
}
_EXCLUSION = {"en": re.compile(r"\b(?:except|other than)\b"), "ja": re.compile(r"(?:以外|を除)"),
              "zh-Hans": re.compile(r"(?:除了|以外|排除)")}
_SCOPE_PREFIX = {
    "en": {"personal": "personal profile only:", "work": "work profile only:"},
    "ja": {"personal": "個人用の設定に限って、", "work": "仕事用の設定に限って、"},
    "zh-Hans": {"personal": "仅在个人配置中，", "work": "仅在工作配置中，"},
}
_SCOPE_MENTION = {
    "en": re.compile(r"\b(?:personal|work) (?:profile|account|workspace)\b"), "ja": re.compile(r"(?:個人用|仕事用)"),
    "zh-Hans": re.compile(r"(?:个人配置|工作配置)"),
}
_READ_ONLY = {"en": re.compile(r"\b(?:whether|which alarm|what alarms)\b"),
              "ja": re.compile(r"(?:されていますか|されているか|か確認)"),
              "zh-Hans": re.compile(r"(?:是否|有没有|哪些闹钟)")}
_CJK_NUMBERS = "0-9〇零一二三四五六七八九十百两兩"


def normalized(text: str) -> str:
    return " ".join(normalize("NFKC", text).casefold().split())


def _literal(language: str, text: str, *, time_label: bool = False) -> re.Pattern:
    escaped = re.escape(normalized(text))
    if language == "en":
        return re.compile(rf"(?<!\w){escaped}(?!\w)")
    if time_label:
        return re.compile(rf"(?<![{_CJK_NUMBERS}]){escaped}(?![{_CJK_NUMBERS}])")
    return re.compile(escaped)


@dataclass(frozen=True)
class AlarmReference:
    id: str
    scope: str
    label: str


@dataclass(frozen=True)
class AlarmContext:
    actor: str
    scopes: tuple[str, ...]
    permitted_scope: str
    references: tuple[AlarmReference, ...]
    energy: float

    def request(self, action: str, target: str) -> Request:
        return Request(action, "complete", self.actor, target, "owner", "alarm", ("ready",), self.energy)


@dataclass(frozen=True)
class Interpretation:
    status: str
    request: Request | None = None


def reviewed_additions(revisions, corpus, languages):
    """Verify phrase provenance and reject duplicate or conflicting readings."""
    lexicons = {language: {action: list(words) for action, words in BASE[language].items()}
                for language in languages}
    result = []
    for language, action, word, source in revisions:
        if language not in lexicons:
            continue
        row = corpus[str(source)]
        if (row["partition"] != "dev" or row["intent"] != action
                or not _literal(language, word).search(normalized(row["locales"][language]["utt"]))):
            raise ValueError(f"unverified glossary addition for MASSIVE row {source}")
        words = lexicons[language]
        if any(normalized(word) == normalized(existing) for forms in words.values() for existing in forms):
            raise ValueError(f"duplicate glossary form in {language}")
        words[action].append(word)
        result.append([language, action, word, source])
    return result


class AnnotatedAlarmAdapter:
    """Map an alarm intent only with one action, scope and catalog reference."""

    def __init__(self, additions=()):
        words = {language: {action: list(forms) for action, forms in rows.items()}
                 for language, rows in BASE.items()}
        for language, action, phrase, _ in additions:
            words[language][action].append(phrase)
        self.actions = {language: {action: tuple(_literal(language, item) for item in forms)
                                   for action, forms in rows.items()} for language, rows in words.items()}

    def convert(self, language: str, utterance: str, context: AlarmContext) -> Interpretation:
        text = normalized(utterance)
        if _NEGATION[language].search(text):
            return Interpretation("negation")
        if _EXCLUSION[language].search(text) or _READ_ONLY[language].search(text):
            return Interpretation("unsupported_scope")

        chosen = None
        for scope, marker in _SCOPE_PREFIX[language].items():
            prefix = normalized(marker)
            if text.startswith(prefix):
                chosen, text = scope, text[len(prefix):].lstrip()
                break
        if _SCOPE_MENTION[language].search(text) or (chosen is None and len(context.scopes) != 1):
            return Interpretation("ambiguous_scope")
        scope = chosen if chosen is not None else context.scopes[0]
        if scope not in context.scopes or scope != context.permitted_scope:
            return Interpretation("out_of_scope")

        targets = {entry.id for entry in context.references if entry.scope == scope
                   and _literal(language, entry.label, time_label=True).search(text)}
        if len(targets) != 1:
            return Interpretation("ambiguous_reference" if targets else "unresolved_reference")

        actions = [action for action, patterns in self.actions[language].items()
                   if any(pattern.search(text) for pattern in patterns)]
        if len(actions) != 1:
            return Interpretation("ambiguous_action" if actions else "unknown_action")
        return Interpretation("mapped", context.request(actions[0], targets.pop()))
