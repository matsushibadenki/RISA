"""Optionally retain a positive alarm clause with a disjoint scope exclusion."""

import re

from risa.evaluation.annotated_alarm_adapter import AnnotatedAlarmAdapter, Interpretation, normalized


_SCOPE_NAMES = {
    "en": {"personal": "personal", "work": "work"},
    "ja": {"個人用": "personal", "仕事用": "work"},
    "zh-Hans": {"个人": "personal", "工作": "work"},
}
_LEADING_SCOPE = {
    "en": re.compile(r"(?:(?:only )?(?:in|for|on) )?(?:(?:the|my) )?(personal|work) "
                     r"(?:profile|settings|configuration)(?: only)?\s*[:,]\s*"),
    "ja": re.compile(r"(個人用|仕事用)の設定に限って、\s*"),
    "zh-Hans": re.compile(r"仅在(个人|工作)(?:配置|设置)中[,，]\s*"),
}
_EN_TRAILING_SCOPE = re.compile(r"\s+(?:only )?(?:in|for|on|from|within) (?:(?:the|my) )?(personal|work) "
                               r"(?:profile|settings|configuration)(?: only)?$")
_EN_LABELLED_SET = re.compile(r"\bset (the|an|my) (r[0-9]+) alarm\b")
_EXCLUDED_SCOPE = {
    "en": re.compile(r"(?:please )?(?:do not|don['’]t|never) (?:change|modify|alter|touch) "
                     r"(?:(?:the|my) )?(personal|work) (?:profile|settings|configuration)"),
    "ja": re.compile(r"(個人用|仕事用)の設定(?:は|を)変更しないで(?:ください)?"),
    "zh-Hans": re.compile(r"(?:请)?(?:不要|不得|别)(?:更改|修改|改动)(个人|工作)(?:配置|设置)"),
}
_STANDARD_PREFIX = {
    "en": {"personal": "personal profile only:", "work": "work profile only:"},
    "ja": {"personal": "個人用の設定に限って、", "work": "仕事用の設定に限って、"},
    "zh-Hans": {"personal": "仅在个人配置中，", "work": "仅在工作配置中，"},
}
_SENTENCE_END = re.compile(r"[。.!;]+")
_FIRST_END = re.compile(r"([。.!?;]+)")
_ADDITIONAL_STATEMENT = re.compile(r"(?:[。!?;]|\.(?=\s|$))\s*(?=\w)")
_BODY_SCOPE = {
    "en": re.compile(r"\b(?:work|personal) (?:profile|settings|configuration|account|workspace)\b"),
    "ja": re.compile(r"(?:個人用|仕事用)"),
    "zh-Hans": re.compile(r"(?:个人|工作)(?:配置|设置)"),
}


class ScopedAlarmAdapter(AnnotatedAlarmAdapter):
    """Apply the existing converter to a single explicitly permitted clause."""

    def __init__(self, additions=(), *, allow_disjoint_exclusion: bool = False, reject_extra_clause: bool = True):
        super().__init__(additions)
        self.allow_disjoint_exclusion = allow_disjoint_exclusion
        self.reject_extra_clause = reject_extra_clause

    def convert(self, language, utterance, context):
        text = normalized(utterance)
        parts = _FIRST_END.split(text, maxsplit=1)
        clause = parts[0]
        prefix = _LEADING_SCOPE[language].match(clause)
        trailing = _EN_TRAILING_SCOPE.search(clause) if language == "en" and prefix is None else None
        if prefix is not None:
            scope, body = _SCOPE_NAMES[language][prefix[1]], clause[prefix.end():]
        elif trailing is not None:
            scope, body = trailing[1], clause[:trailing.start()]
        else:
            return super().convert(language, text, context)
        if language == "en":
            body = _EN_LABELLED_SET.sub(r"set \1 alarm \2", body)
        body += "".join(parts[1:])
        if self.allow_disjoint_exclusion and "?" not in body:
            clauses = [clause.strip() for clause in _SENTENCE_END.split(body) if clause.strip()]
            if len(clauses) == 2:
                exclusion = _EXCLUDED_SCOPE[language].fullmatch(clauses[1])
                if exclusion is not None:
                    excluded = _SCOPE_NAMES[language][exclusion[1]]
                    if excluded != scope and excluded in context.scopes:
                        body = clauses[0]
        result = super().convert(language, f"{_STANDARD_PREFIX[language][scope]} {body}", context)
        if result.request is not None:
            if _BODY_SCOPE[language].search(body):
                return Interpretation("ambiguous_scope")
            if self.reject_extra_clause and _ADDITIONAL_STATEMENT.search(body):
                return Interpretation("ambiguous_scope")
        return result
