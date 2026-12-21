from __future__ import annotations

import re

from .models import ParsedDocument

MARKER_PATTERNS = (
    re.compile(r"\bтрудовой\s+договор\b", re.IGNORECASE),
    re.compile(r"\bработодател[ьяюем]\w*\b", re.IGNORECASE),
    re.compile(r"\bработник\w*\b", re.IGNORECASE),
    re.compile(r"\bтрудов\w+\s+функци\w*\b", re.IGNORECASE),
    re.compile(r"\bмест[оауе]\w*\s+работы\b", re.IGNORECASE),
    re.compile(r"\bоплат\w+\s+труда\b", re.IGNORECASE),
    re.compile(r"\bдолжностн\w+\s+оклад\w*\b", re.IGNORECASE),
    re.compile(r"\bрежим\w*\s+рабочего\s+времени\b", re.IGNORECASE),
    re.compile(r"\bоплачиваем\w+\s+отпуск\w*\b", re.IGNORECASE),
    re.compile(r"\bиспытани\w*\b", re.IGNORECASE),
    re.compile(r"\bиспытательн\w+\s+срок\w*\b", re.IGNORECASE),
)

HEADER_PATTERN = re.compile(r"\bтрудовой\s+договор\b", re.IGNORECASE)
NUMBERED_CLAUSE_PATTERN = re.compile(r"(?:^|\s)\d+(?:\.\d+)*[.)]?\s+")


NDA_HEADER_PATTERN = re.compile(
    r"\b(?:соглашени\w*|договор\w*)\s+(?:о\s+)?(?:конфиденциальност\w*|неразглашени\w*)\b"
    r"|\bnda\b",
    re.IGNORECASE,
)
NDA_MARKER_PATTERNS = (
    re.compile(r"\bконфиденциальн\w+\s+информаци\w*\b", re.IGNORECASE),
    re.compile(r"\bраскрывающ\w+\s+сторон\w*\b|\bпередающ\w+\s+сторон\w*\b", re.IGNORECASE),
    re.compile(r"\bполучающ\w+\s+сторон\w*\b|\bпринимающ\w+\s+сторон\w*\b", re.IGNORECASE),
    re.compile(r"\bне\s+разглаша\w*\b|\bнеразглашени\w*\b", re.IGNORECASE),
    re.compile(r"\bкоммерческ\w+\s+тайн\w*\b", re.IGNORECASE),
)


def is_supported_nda(document: ParsedDocument) -> bool:
    text = " ".join(block.text for block in document.blocks).lower()
    if not text:
        return False
    marker_count = sum(bool(pattern.search(text)) for pattern in NDA_MARKER_PATTERNS)
    has_numbered_sections = bool(NUMBERED_CLAUSE_PATTERN.search(text))
    return (
        bool(NDA_HEADER_PATTERN.search(text[:1500]))
        and not HEADER_PATTERN.search(text[:1500])
        and marker_count >= 2
        and has_numbered_sections
    )


def is_supported_employment_contract(document: ParsedDocument) -> bool:
    text = " ".join(block.text for block in document.blocks).lower()
    if not text:
        return False
    preamble = text[:1500]
    marker_count = sum(bool(pattern.search(text)) for pattern in MARKER_PATTERNS)
    has_numbered_sections = bool(NUMBERED_CLAUSE_PATTERN.search(text))
    return bool(HEADER_PATTERN.search(preamble)) and marker_count >= 3 and has_numbered_sections
