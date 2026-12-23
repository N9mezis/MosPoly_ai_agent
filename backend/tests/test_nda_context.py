"""Контекст NDA: стороны, роли, направление обмена, право, даты, уточнения."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from app.analysis.analyzer import ContractAnalyzer
from app.analysis.context_check import (
    ContextClarificationRequired,
    effective_context,
    evaluation_date,
    resolve_context,
)
from app.core.errors import AppError
from app.domain.context import UNKNOWN, FactSource
from app.domain.models import ParsedDocument, RegulationChunk, TextBlock
from app.domain.profiles import nda
from app.domain.profiles.nda_context import extract_nda_context
from app.knowledge.memory import KnowledgeBase
from app.llm.client import MockLLMClient
from app.llm.embeddings import HashingEmbedder

TODAY = date(2026, 12, 15)
SPEC = nda.PROFILE.context

ONE_WAY = [
    "Соглашение о неразглашении",
    "г. Москва «01» сентября 2026 г.",
    "ООО «Альфа», именуемое в дальнейшем «Раскрывающая сторона», в лице сотрудника "
    "[PERSON], и ООО «Бета», именуемое в дальнейшем «Получающая сторона», заключили "
    "настоящее Соглашение (далее — «Соглашение»).",
    "1.1 Получающая сторона обязуется не разглашать сведения о проекте.",
    "1.2 Сотрудники Получающей стороны допускаются к сведениям по списку.",
    "5.1 Соглашение регулируется законодательством Российской Федерации.",
]
MUTUAL = [
    "Соглашение о конфиденциальности",
    "01.09.2026",
    "ООО «Альфа» (далее — «Компания») и ООО «Бета» (далее — «Партнёр») заключили соглашение.",
    "1.1 Каждая из Сторон обязуется не разглашать конфиденциальную информацию другой Стороны.",
    "2.1 Переданные сведения составляют коммерческую тайну.",
    "5.1 Споры разрешаются в соответствии с законодательством Российской Федерации.",
]


def _blocks(paragraphs: list[str]) -> list[TextBlock]:
    return [TextBlock(block_id=f"p{i}", text=text) for i, text in enumerate(paragraphs)]


def _context(paragraphs: list[str]):
    return extract_nda_context(_blocks(paragraphs), evaluation_date=TODAY)


def test_one_way_nda_roles_come_from_text() -> None:
    context = _context(ONE_WAY)

    assert context.value("exchange") == "one_way"
    assert context.value("disclosing_party") == "Раскрывающая сторона"
    assert context.value("receiving_party") == "Получающая сторона"
    assert context.value("governing_law") == "ru"
    assert context.value("contract_date") == "2026-09-01"
    assert context.facts["exchange"].source is FactSource.TEXT
    assert context.facts["governing_law"].quote


def test_mutual_nda_is_distinguished_from_one_way() -> None:
    context = _context(MUTUAL)

    assert context.value("exchange") == "mutual"
    assert {party.role for party in context.parties} == {"both"}
    assert context.value("trade_secret_regime") == "declared"
    assert context.value("contract_date") == "2026-09-01"


def test_uploader_and_employees_are_not_parties() -> None:
    context = _context(ONE_WAY)

    designations = [party.designation for party in context.parties]
    assert designations == ["Раскрывающая сторона", "Получающая сторона"]
    assert context.value("represented_party") == UNKNOWN


def test_missing_context_requires_clarification_instead_of_guessing() -> None:
    paragraphs = ["Соглашение о конфиденциальности", "1.1 Информация не разглашается."]

    with pytest.raises(ContextClarificationRequired) as error:
        resolve_context(SPEC, _blocks(paragraphs), {}, today=TODAY)

    missing = {item["name"] for item in error.value.details["missing"]}
    assert missing == {"governing_law", "contract_date", "exchange"}
    assert error.value.status_code == 409


def test_one_way_without_roles_asks_for_parties() -> None:
    paragraphs = [*ONE_WAY[:1], *ONE_WAY[3:]]
    clarifications = {"contract_date": "2026-09-01", "exchange": "one_way"}

    with pytest.raises(ContextClarificationRequired) as error:
        resolve_context(SPEC, _blocks(paragraphs), clarifications, today=TODAY)

    missing = {item["name"] for item in error.value.details["missing"]}
    assert missing == {"disclosing_party", "receiving_party"}


def test_clarifications_are_stored_separately_from_extracted_facts() -> None:
    paragraphs = ["Соглашение о конфиденциальности", "1.1 Информация не разглашается."]
    clarifications = {
        "governing_law": "ru",
        "contract_date": "2026-09-01",
        "exchange": "mutual",
        "evaluation_date": "2026-10-01",
    }

    snapshot = resolve_context(SPEC, _blocks(paragraphs), clarifications, today=TODAY)

    assert snapshot["clarifications"] == clarifications
    assert snapshot["extracted"]["facts"]["governing_law"]["value"] == UNKNOWN
    effective = effective_context(snapshot)
    assert effective.facts["governing_law"].source is FactSource.USER
    assert evaluation_date(effective, SPEC) == date(2026, 10, 1)


def test_evaluation_date_defaults_to_run_date() -> None:
    snapshot = resolve_context(SPEC, _blocks(ONE_WAY), {}, today=TODAY)

    assert evaluation_date(effective_context(snapshot), SPEC) == TODAY


def test_foreign_law_blocks_russian_norms() -> None:
    paragraphs = [*ONE_WAY[:5], "5.1 Применимым правом является право Англии."]

    with pytest.raises(AppError) as error:
        resolve_context(SPEC, _blocks(paragraphs), {}, today=TODAY)

    assert error.value.code == "norms_not_applicable"


def test_conflicting_law_clauses_are_not_guessed() -> None:
    paragraphs = [*ONE_WAY, "6.1 Применимым правом является право Англии."]

    assert _context(paragraphs).value("governing_law") == UNKNOWN


@pytest.mark.parametrize(
    "clarifications",
    [{"governing_law": "uk"}, {"contract_date": "1 сентября"}, {"weather": "ясно"}],
)
def test_invalid_clarifications_are_rejected(clarifications) -> None:
    with pytest.raises(AppError) as error:
        resolve_context(SPEC, _blocks(ONE_WAY), clarifications, today=TODAY)

    assert error.value.code == "invalid_clarification"


def test_trade_secret_rule_follows_declared_regime() -> None:
    quote = nda.LAW_QUOTES["nda_trade_secret_list_missing"][2]
    knowledge = KnowledgeBase(
        chunks=[
            RegulationChunk(
                chunk_id="kt-10",
                source_id=nda.TRADE_SECRET_LAW,
                source_title="О коммерческой тайне",
                article="10",
                text=f"1) {quote};",
            )
        ],
        embedder=HashingEmbedder(),
    )
    document = ParsedDocument(filename="nda.docx", blocks=_blocks(MUTUAL))
    analyzer = ContractAnalyzer(knowledge, MockLLMClient(), profile=nda.PROFILE, top_k=1)
    declared = effective_context(resolve_context(SPEC, document.blocks, {}, today=TODAY))
    not_declared = effective_context(
        resolve_context(SPEC, document.blocks, {"trade_secret_regime": "not_declared"}, today=TODAY)
    )

    with_regime = asyncio.run(analyzer.analyze_document(document, context=declared))
    without_regime = asyncio.run(analyzer.analyze_document(document, context=not_declared))

    assert "nda_trade_secret_list_missing" in {r.rule_id for r in with_regime.results}
    assert "nda_trade_secret_list_missing" not in {r.rule_id for r in without_regime.results}
