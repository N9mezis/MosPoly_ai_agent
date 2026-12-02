from __future__ import annotations

import re

from .models import (
    CheckStatus,
    ChunkCheckResult,
    ContractChunk,
    LLMChunkResult,
    RetrievedRegulation,
)

NO_VIOLATION_COMMENT_PATTERN = re.compile(
    r"(?:"
    r"нарушени\w*\s+отсутств\w*|"
    r"не\s+явля\w*\s+нарушени\w*|"
    r"не\s+наруша\w*|"
    r"соответству\w*\s+(?:норм\w*|требовани\w*)|"
    r"услови\w*\s+законн\w*|"
    r"в\s+пределах\s+(?:допустим\w*|установленн\w*)"
    r")",
    re.IGNORECASE,
)

MISSING_TERM_COMMENT_PATTERN = re.compile(
    r"(?:"
    r"не\s+(?:указ\w*|упомин\w*|содерж\w*|предусмотр\w*|уточн\w*|устанавлива\w*|"
    r"определ\w*|конкретизир\w*|оговар\w*|гарантир\w*)|"
    r"лишь\s+на|только\s+на|"
    r"отсутству\w*\s+(?:информац\w*|сведен\w*|услови\w*|указан\w*)"
    r")",
    re.IGNORECASE,
)

# Маркеры прямого количественного или запретительного противоречия (без общих слов «нарушает/противоречит»,
# которые модель пишет в любом комментарии).
DIRECT_CONFLICT_HINT_PATTERN = re.compile(
    r"(?:"
    r"вместо|превыша|менее|ниже|короче|длиннее|реже|"
    r"минимальн\w*\s+[^.\n]{0,30}\d+|"
    r"не\s+менее\s+\d+|не\s+более\s+\d+|не\s+реже|"
    r"один\s+раз\s+в\s+месяц|"
    r"запрещ|ограничива|ухудша|лиша|неправомерн|незаконн|без\s+согласия"
    r")",
    re.IGNORECASE,
)

ARTICLE_PREFIX_PATTERN = re.compile(
    r"^\s*(?:(?:ч\.?|часть|п\.?|пункт)\s*\d+(?:\.\d+)?\s+)?"
    r"(?:ст\.?|статья)\s*\d+(?:\.\d+)?(?:\s*тк\s*рф)?\s*[:.—-]\s*",
    re.IGNORECASE,
)

PLACEHOLDER_ONLY = re.compile(r"^[\s\W]*(?:\[[A-Z_]+\][\s\W]*)+$")
_QUOTE_TRANSLATION = str.maketrans({"«": '"', "»": '"', "“": '"', "”": '"', "„": '"'})
_OUTER_QUOTE_PAIRS = (('"', '"'), ("'", "'"), ("«", "»"), ("„", "“"), ("“", "”"))


def _only_placeholders(quote: str) -> bool:
    """«[PERSON]», «[PERSON], [PASSPORT]» — метки обезличивания, а не текст договора."""
    return bool(quote) and bool(PLACEHOLDER_ONLY.match(quote))


def _strip_outer_quotes(text: str) -> str:
    cleaned = text.strip()
    while len(cleaned) >= 2:
        stripped = False
        for left, right in _OUTER_QUOTE_PAIRS:
            if cleaned.startswith(left) and cleaned.endswith(right):
                cleaned = cleaned[len(left) : len(cleaned) - len(right)].strip()
                stripped = True
                break
        if not stripped:
            break
    return cleaned


def _normalize(text: str) -> str:
    return " ".join(text.lower().replace("ё", "е").translate(_QUOTE_TRANSLATION).split())


def _normalized_contains(container: str, quote: str) -> bool:
    normalized_container = _normalize(container)
    normalized_quote = _normalize(_strip_outer_quotes(quote))
    return bool(normalized_quote) and normalized_quote in normalized_container


def _law_quote_matches(regulation_text: str, raw_quote: str) -> bool:
    if not raw_quote.strip():
        return False
    cleaned = _strip_outer_quotes(raw_quote)
    cleaned = ARTICLE_PREFIX_PATTERN.sub("", cleaned).strip()
    cleaned = _strip_outer_quotes(cleaned)
    if _normalized_contains(regulation_text, cleaned):
        return True
    if "..." in cleaned or "…" in cleaned:
        parts = [
            _normalize(part)
            for part in re.split(r"\.\.\.|…", cleaned)
            if len(_normalize(part)) >= 12
        ]
        if not parts or sum(len(part) for part in parts) < 20:
            return False
        norm_text = _normalize(regulation_text)
        pos = 0
        for part in parts:
            found = norm_text.find(part, pos)
            if found == -1:
                return False
            pos = found + len(part)
        return True
    return False


def validate_chunk_result(
    result: LLMChunkResult,
    chunk: ContractChunk,
    regulations: list[RetrievedRegulation],
    *,
    allow_warning: bool = False,
    allow_missing_contract_quote: bool = False,
) -> ChunkCheckResult:
    notes: list[str] = []
    status = result.status
    source = result.source
    regulation_chunk_id: str | None = None

    contract_quote_valid = _normalized_contains(chunk.text, result.contract_quote)
    matching_regulation = next(
        (
            item.regulation
            for item in regulations
            if _law_quote_matches(item.regulation.text, result.law_quote)
        ),
        None,
    )
    law_quote_valid = matching_regulation is not None

    if matching_regulation is not None:
        source = matching_regulation.citation
        regulation_chunk_id = matching_regulation.chunk_id

    if result.contract_quote and not contract_quote_valid:
        notes.append("Цитата договора отсутствует в проверяемом чанке")
    if result.law_quote and not law_quote_valid:
        notes.append("Цитата нормы отсутствует в найденных нормативных фрагментах")

    if status in {CheckStatus.VIOLATION, CheckStatus.WARNING} and _only_placeholders(
        result.contract_quote
    ):
        status = CheckStatus.NOT_APPLICABLE
        notes.append("Вывод скрыт: цитата договора состоит из меток обезличивания")

    if status == CheckStatus.WARNING and not allow_warning:
        status = CheckStatus.NOT_APPLICABLE
        notes.append("Чанковые предупреждения скрыты: они проверяются на уровне договора")

    if status == CheckStatus.VIOLATION:
        if NO_VIOLATION_COMMENT_PATTERN.search(result.comment):
            status = CheckStatus.NOT_APPLICABLE
            notes.append("Вывод скрыт: комментарий сам отрицает нарушение")
        elif MISSING_TERM_COMMENT_PATTERN.search(
            result.comment
        ) and not DIRECT_CONFLICT_HINT_PATTERN.search(result.comment):
            status = CheckStatus.NOT_APPLICABLE
            notes.append(
                "Вывод скрыт: отсутствие условия проверяется для всего договора, "
                "а не как прямое противоречие отдельного пункта"
            )

    if status in {CheckStatus.VIOLATION, CheckStatus.WARNING}:
        contract_evidence_valid = contract_quote_valid or (
            allow_missing_contract_quote
            and chunk.chunk_id == "document"
            and not result.contract_quote
        )
        gates_passed = all(
            (
                source,
                result.comment,
                contract_evidence_valid,
                law_quote_valid,
            )
        )
        if not gates_passed:
            status = CheckStatus.NOT_APPLICABLE
            notes.append("Вывод скрыт из-за отсутствия точных подтверждающих цитат")

    top_score = regulations[0].similarity_score if regulations else None
    return ChunkCheckResult(
        chunk_id=chunk.chunk_id,
        status=status,
        source=source,
        contract_quote=result.contract_quote,
        law_quote=result.law_quote,
        comment=result.comment,
        recommendation=result.recommendation,
        retrieval_score=top_score,
        validation_notes=notes,
        regulation_chunk_id=regulation_chunk_id,
    )
